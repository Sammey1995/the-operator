"""Option A — the advisory seat judge (Samuel's decisions, Dec 11, 2026).

One AI seat may rule, once, on a FINISHED panel record: does the
panel's body of answers support the conclusion they converge on? The
ruling is advisory — it binds nothing, ends nothing, and is recorded in
the record beside Muse's vote, labeled in its schema and in every
rendering as what it is: a contestant's vote, not the operator's.

Why this module is shaped the way it is:

* **No loop.** Project Decision 4 (DESIGN.md, Dec 1, 2026) keeps the
  consensus loop out of this program: the program provides ask tools,
  and the operator carries rounds manually. A judge ask is one more
  single, explicit ask — it runs no rounds, carries no cross-talk, and
  terminates nothing. Samuel's Dec 11, 2026 addendum to DESIGN.md
  records that this helper is permitted precisely because it is not
  `panel_consult` machinery; the verdict, like Muse's vote, is
  supplied from outside the mechanical layer and recorded, never
  manufactured by it.
* **Blind to the operator's vote.** The judge prompt is built from the
  record with the `votes` array withheld (`record_for_judge`). If the
  judge saw Muse's vote first, a "judge agrees with Muse" track
  record would measure anchoring, not judgment. The full record is the
  join point: vote and verdict meet only after the verdict exists.
* **Fail-closed parsing.** `parse_judge_verdict` returns None on any
  doubt and never returns a partial verdict. A judge feature whose
  parser can be fooled — by an echoed record, by a rambling reply, by
  the prompt's own format example — would manufacture rulings nobody
  made, which is worse than no judge at all.
* **Labeling in the schema, not in prose.** `judge.binding` and
  `judge.contestant` are mandatory fields set by this program from the
  run's configuration, never taken from the seat's reply text, and
  `render_verdict` prefixes every rendered ruling with the contestant
  label. There is no code path that renders a seat verdict bare.
* **A pinned channel.** For the standing judge (Gemini), `run_judge`
  calls the Panel's API engine directly, bypassing `ask_gemini()`'s
  route modes: under GeminiRoute=both that method returns two answers,
  and under an auth failure it silently falls back to the browser
  route. A judge whose channel changes shape mid-experiment ruins the
  comparability of the track record this feature exists to accumulate,
  so the channel is pinned and `judge.route` records the pin.
"""

import copy
import hashlib
import secrets
import time
from datetime import datetime

from .provenance import record_is_eligible

RECORD_SCHEMA = "the-operator/panel-record/1"
VERDICT_SCHEMA = "the-operator/judge-verdict/1"

# The fixed line that opens the judge's ruling block. The parser reads
# only what follows the LAST line exactly equal to this (see
# parse_judge_verdict), and the prompt's own format example is indented
# so an echoed prompt can never present a parseable block.
RULING_HEADER = "JUDGE RULING"

# Seats that exist on the panel. Perplexity is in the tuple because it
# is a seat — it is excluded from judge CANDIDACY in run_judge, which
# is a different thing from not existing.
SEATS = ("gemini", "chatgpt", "perplexity")
EXCLUDED_JUDGE_SEATS = ("perplexity",)


# ---------------------------------------------------------------------------
# Panel record — the format the judge consumes (DESIGN.md §5's "Panel
# result object", revived as data). A plain JSON-shaped dict, so records
# can be saved, diffed, and handed to the CLI verb as files.
# ---------------------------------------------------------------------------

def new_run_id():
    """A run id that sorts by time and is unique enough to tell two
    panels in the same second apart: local ISO time with timezone,
    plus a short random suffix."""
    return f"{datetime.now().astimezone().isoformat(timespec='seconds')}-panel-{secrets.token_hex(2)}"


def new_panel_record(question, run_id=None):
    """A fresh, empty panel record for `question`. `votes` starts
    empty and is keyed by voter identity as votes are added — Muse's
    vote and a seat judge's verdict must be able to coexist in one
    record without either overwriting the other, which a single
    "the vote" field could not promise."""
    return {
        "schema": RECORD_SCHEMA,
        "run_id": run_id or new_run_id(),
        "question": question,
        "rounds": [],
        "votes": [],
    }


def add_round(record, answers):
    """Append one round of answers ({seat: {"answer", "status",
    "verdict"}}) to the record, numbered by position. Returns the
    record for chaining."""
    record.setdefault("rounds", []).append(
        {"round": len(record["rounds"]), "answers": answers}
    )
    return record


def add_vote(record, voter, agree, reason, role="operator", contestant=False):
    """Append one vote to the record's `votes` list. Every entry
    carries `contestant` in the data itself, not just in surrounding
    prose — a reader (or a renderer) must be able to tell a seat's
    vote from the operator's without trusting the context it was
    quoted in."""
    record.setdefault("votes", []).append(
        {
            "voter": voter,
            "role": role,
            "contestant": bool(contestant),
            "agree": bool(agree),
            "reason": reason,
        }
    )
    return record


def validate_panel_record(record):
    """True only when `record` is shaped like a panel record this
    module can work with. Never raises: the CLI verb and the MCP tool
    take records from files and callers, and a malformed record must
    be a clean refusal, not a traceback. Deliberately checks shape,
    not content — whether an answer is any good is the judge's
    problem, not the format's."""
    if not isinstance(record, dict):
        return False
    if record.get("schema") != RECORD_SCHEMA:
        return False
    if not isinstance(record.get("question"), str) or not record["question"]:
        return False
    rounds = record.get("rounds")
    if not isinstance(rounds, list):
        return False
    for entry in rounds:
        if not isinstance(entry, dict):
            return False
        if not isinstance(entry.get("round"), int):
            return False
        answers = entry.get("answers")
        if not isinstance(answers, dict):
            return False
        for ans in answers.values():
            if not isinstance(ans, dict) or not isinstance(ans.get("answer"), str):
                return False
    if not isinstance(record.get("votes"), list):
        return False
    return True


def record_for_judge(record):
    """The judge's view of a record: a deep copy with `votes` removed.

    The blindness rule (see the module docstring) is enforced here, at
    the one place a record is turned into judge input, rather than by
    every caller remembering to withhold the votes itself. The copy is
    deep so nothing the judge path does to its view can reach back
    into the caller's record — the original stays the join point."""
    view = copy.deepcopy(record)
    view.pop("votes", None)
    return view


def attach_judge_verdict(record, verdict):
    """Record a seat judge's verdict in the record, under
    `judge_verdicts` — BESIDE `votes`, never inside it, so a seat's
    ruling can never overwrite, or be mistaken for, the operator's
    vote. Refuses (ValueError) a verdict object that fails validation:
    an unlabeled ruling must not be able to enter a record quietly."""
    if not validate_judge_verdict(verdict):
        raise ValueError("judge verdict fails validation (missing mandatory labeling fields)")
    record.setdefault("judge_verdicts", []).append(verdict)
    return record


# ---------------------------------------------------------------------------
# The judge prompt — one self-contained prompt built from the record
# minus its votes. Self-contained because no seat can be assumed to
# remember the panel: browser seats are session-bound and the API seat
# is stateless, so everything the judge needs must be in this text.
# ---------------------------------------------------------------------------

def _answer_parts(value):
    """Normalize one answers-dict value to (answer, status, verdict).
    The record shape says dicts; a bare string is tolerated as an
    answer with no metadata, because records assembled by hand (the
    CLI path) should degrade to a plainer prompt, not an exception."""
    if isinstance(value, dict):
        return value.get("answer") or "", value.get("status") or "ok", value.get("verdict")
    return str(value), "ok", None


# -- Truncated-answer gating (Samuel, Dec 17, 2026) -------------------------
# A truncated answer (FIX-069's flag: the provider stopped mid-answer --
# MAX_TOKENS, SAFETY, RECITATION) is INCOMPLETE: never a vote, never an
# agreement, never support. The ask status stays in the fixed STATUSES
# vocabulary ("ok", the ask succeeded); "incomplete" is the round-record
# panel_status, the same precedent as a UI stub's "no_answer", and the
# truncated flag rides beside it. There is no consensus tally in this
# program (Decision 4 -- the operator carries rounds), so enforcement
# is here, at the one consumer that could manufacture agreement from a
# partial, plus consensus_eligible_seats() for a driver tallying by
# hand. Only the Gemini API route reports a truncation signal today;
# ChatGPT/Perplexity report none, and none is invented for them -- but
# any seat whose record carries the flag is gated identically, so a
# future signal needs no new policy.

def answer_is_incomplete(value):
    """True when a record answer is truncated/incomplete, by any of the
    spellings the record can carry (flag, panel_status, or a round
    status already mapped to "incomplete")."""
    return isinstance(value, dict) and bool(
        value.get("truncated") is True
        or value.get("panel_status") == "incomplete"
        or value.get("status") == "incomplete")


def _latest_answers(rounds):
    """Each seat's LAST record entry. Latest decides eligibility: a
    seat whose final word was cut off has no final position, whatever
    an earlier round held, and a seat that completed a later round is
    not punished for an earlier partial."""
    latest = {}
    for entry in rounds or []:
        if isinstance(entry, dict):
            latest.update(entry.get("answers") or {})
    return latest


def consensus_eligible_seats(rounds):
    """Seats a consensus may count: latest answer complete, ok, and
    non-empty. Refusals, errors, and incompletes are all out -- a
    tally over anything else manufactures agreement."""
    # One eligibility rule, shared with the seat gate
    # (provenance.record_is_eligible): ok, complete, delivery not
    # unverified, no stub/wall class.  A second copy here is exactly
    # how FIX-084's fragment could be demoted at the seat and counted
    # at the judge.  Suspicious stays eligible (Samuel, settled).
    return [seat for seat, value in sorted(_latest_answers(rounds).items())
            if record_is_eligible(value)]


def answer_is_suspicious_padded_label(value):
    """True when the record carries the FIX-055 padded-label warning,
    by flag or by the warning object itself."""
    if not isinstance(value, dict):
        return False
    warning = value.get("warning")
    return bool(value.get("suspicious_padded_label") is True
                or (isinstance(warning, dict)
                    and warning.get("kind") == "suspicious_padded_label"))


def suspicious_padded_label_seats(rounds):
    """Seats whose latest answer is flagged suspicious (FIX-055,
    Samuel Dec 17, 2026). They REMAIN consensus-eligible -- flagged
    for the driver but still counted unless the driver refuses them --
    so a tallying driver calls this beside consensus_eligible_seats()
    and sees exactly which counted votes carry the warning."""
    return sorted(seat for seat, value in _latest_answers(rounds).items()
                  if answer_is_suspicious_padded_label(value))


def _incomplete_seats(rounds):
    # Support-refusal set: incomplete AND unverified/non-eligible
    # answer-shaped seats.  A judge naming any of them as support
    # ruled on a vote that does not exist (FIX-084/087/089), whatever
    # the prompt labels said.
    return {seat for seat, value in _latest_answers(rounds).items()
            if isinstance(value, dict) and value.get("answer")
            and not record_is_eligible(value)
            and value.get("status") != "refused"}


def build_judge_prompt(question, rounds, blind_seats=False):
    """Build the one judge prompt for a finished panel.

    Deterministic on purpose: seats render in sorted order in every
    round, so two prompts built from the same record are byte-equal —
    a track record accumulated over many panels is only comparable if
    the prompt's shape is pinned by code, not by dict-order luck.

    With blind_seats=True, seat names never appear: each seat is
    relabeled "Seat A", "Seat B", ... in sorted order, consistently
    across rounds. (The standing configuration judges unblinded —
    Samuel is measuring a KNOWN seat's tilt — but the option exists
    because a future experiment may want the seat's identity hidden
    from the judge along with the operator's vote.)
    """
    seats = set()
    for entry in rounds or []:
        if isinstance(entry, dict):
            seats.update((entry.get("answers") or {}).keys())
    labels = {}
    if blind_seats:
        labels = {seat: f"Seat {chr(ord('A') + i)}" for i, seat in enumerate(sorted(seats))}

    def name(seat):
        return labels.get(seat, seat)

    lines = [
        "You are serving as the advisory judge for a completed panel of AI assistants.",
        "You did not operate the panel. Your job is to rule on the panel's finished",
        "record: whether the answers, taken together, support the conclusion they",
        "converge on. Your ruling is advisory only — it binds nothing — and it will",
        "be recorded under your seat's name, labeled as a contestant's vote.",
        "",
        "QUESTION:",
        question,
        "",
    ]
    for idx, entry in enumerate(rounds or []):
        if not isinstance(entry, dict):
            continue
        lines.append(f"ROUND {entry.get('round', idx)}:")
        answers = entry.get("answers") or {}
        for seat in sorted(answers.keys()):
            answer, status, verdict = _answer_parts(answers[seat])
            entry = answers[seat] if isinstance(answers[seat], dict) else {}
            if entry.get("status") == "unverified" or entry.get("delivery_verified") is False:
                # Unverified text is withheld from the JUDGE (it stays
                # in the driver's record): fragments of a brief the
                # seat may never have received can only poison a
                # ruling, and naming the absence keeps it honest.
                lines.append(
                    f"{name(seat)} is UNVERIFIED (delivery/provenance "
                    "not proven): its text is omitted here, it cast no "
                    "vote, and it must not be named in SUPPORT.")
                lines.append("")
                continue
            if answer_is_incomplete(answers[seat]) and entry.get("incomplete_reason") in (
                    "missing_vote", "conditional_ballot_without_condition"):
                # Whole prose, no ballot (FIX-087/089): SHOWN, labelled
                # non-voting -- the panel's refinement was that an
                # actionable objection must not vanish because its
                # last line did.  Truncation below stays withheld.
                lines.append(
                    f"{name(seat)} is INCOMPLETE "
                    f"({entry['incomplete_reason']}): the prose follows "
                    "for its objections only; this seat cast no vote and "
                    "must not be named in SUPPORT.")
                lines.append(answer)
                lines.append("")
                continue
            if answer_is_incomplete(answers[seat]):
                # The partial text is WITHHELD, not merely labeled: a
                # judge shown half an argument will weigh it however
                # the label reads, and half an argument can point the
                # opposite way from the finished one. The seat is
                # named so its absence is honest, and support naming
                # it is refused in run_judge regardless of this text.
                finish = answers[seat].get("finish_reason")
                lines.append(
                    f"{name(seat)} is INCOMPLETE (answer truncated"
                    + (f", finishReason: {finish}" if finish else "")
                    + "): the partial text is omitted. This seat cast no "
                    "vote, must not be named in SUPPORT, and must not be "
                    "treated as agreeing or disagreeing with anything.")
                lines.append("")
                continue
            lines.append(f"{name(seat)} answered (status: {status}):")
            if answer_is_suspicious_padded_label(answers[seat]):
                # Kept, not withheld -- the opposite of truncation.
                # Padding cannot be proven by text alone, so the
                # judge sees the full text AND the suspicion, and
                # weighs it with open eyes instead of either blindly
                # counting a status label or losing a real answer.
                warning = answers[seat].get("warning") or {}
                basis = ", ".join(warning.get("basis") or []) or "padded label shape"
                lines.append(
                    f"SUSPICIOUS: {name(seat)}'s long text opens with a "
                    f"status label and shows padding/structural signals "
                    f"({basis}). It may be a padded UI label rather than "
                    "an answer. The text is kept below; weigh it with "
                    "caution and do not treat label boilerplate as a "
                    "position.")
            lines.append(answer)
            if verdict:
                lines.append(f"{name(seat)} verdict: {verdict}")
            lines.append("")
    lines += [
        "Give your ruling in EXACTLY this format. The ruling block must be the",
        "last thing in your reply, its labels must start at the beginning of",
        "their lines (no indentation), and nothing may follow the VERDICT line.",
        "The format, shown indented here so this instruction cannot be mistaken",
        "for a ruling itself:",
        "",
        f"    {RULING_HEADER}",
        "    CONCLUSION: <one or two sentences naming the conclusion the answers support>",
        "    SUPPORT: <comma-separated names of the seats whose final answers back the conclusion>",
        "    COUNTERARGUMENT: <the strongest argument against that conclusion — required, never optional>",
        "    VERDICT: AGREE",
        "",
        "If you cannot rule in favor of the conclusion, end instead with:",
        "    VERDICT: DISAGREE — <what and why>",
        "Name supporters using exactly the seat names shown above.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The verdict parser — fail-closed. Every rule below exists because a
# parser that guesses manufactures rulings nobody made.
# ---------------------------------------------------------------------------

_LABELS = ("CONCLUSION", "SUPPORT", "COUNTERARGUMENT", "VERDICT")


def _parse_verdict_line(value):
    """Parse a VERDICT value into (agreement, reason) or None.

    Accepts exactly "AGREE", or "DISAGREE" optionally followed by an
    em-dash or hyphen and a reason. Anything else — "AGREE BUT", a
    lowercase variant, a hedged sentence — is not a ruling this parser
    may certify, so it returns None and the whole verdict fails."""
    text = (value or "").strip()
    if text == "AGREE":
        return True, None
    if text == "DISAGREE":
        return False, None
    for sep in ("—", "–", "-"):
        prefix = f"DISAGREE {sep}"
        if text.startswith(prefix):
            reason = text[len(prefix):].strip()
            return False, reason or None
    return None


def parse_judge_verdict(answer, binding=False):
    """Extract a structured ruling from a judge seat's reply, or
    return None. FAIL-CLOSED: any doubt — a missing field, a duplicated
    label with conflicting values, an unparseable verdict line — is
    None, never a partial verdict.

    Anchoring: only the text after the LAST line exactly equal to
    RULING_HEADER is the ruling block. A judge reply may quote or echo
    the record it judged (the test fakes echo prompts wholesale), and
    the record is full of other seats' VERDICT lines; a parser that
    read the first plausible block could certify a contestant's
    cross-talk vote as the judge's ruling — the exact failure this
    feature exists to avoid. Labels must start at column 0, which the
    prompt's indented format example therefore can never satisfy.

    `binding` tightens one rule: an advisory ruling may stand with an
    empty SUPPORT list, but a ruling that would bind must name at
    least one supporting seat — a binding verdict backed by nobody,
    not even arguably, is not a verdict."""
    if not isinstance(answer, str) or not answer.strip():
        return None
    lines = answer.splitlines()
    header_at = None
    for i, line in enumerate(lines):
        if line.rstrip() == RULING_HEADER:
            header_at = i
    if header_at is None:
        return None
    fields = {}
    verdicts = []
    for line in lines[header_at + 1:]:
        for label in _LABELS:
            if line.startswith(label + ":"):
                value = line[len(label) + 1:].strip()
                if label == "VERDICT":
                    verdicts.append(value)
                elif label in fields and fields[label] != value:
                    # A label repeated with a DIFFERENT value means the
                    # reply contains two rulings (or a ruling and a
                    # quotation of one); which is the judge's is not
                    # knowable, so neither is certified.
                    return None
                else:
                    fields[label] = value
                break
    if any(label not in fields for label in ("CONCLUSION", "SUPPORT", "COUNTERARGUMENT")):
        return None
    if not fields["CONCLUSION"] or not fields["COUNTERARGUMENT"]:
        return None
    if not verdicts:
        return None
    parsed = [_parse_verdict_line(v) for v in verdicts]
    if any(p is None for p in parsed):
        return None
    agreements = {p[0] for p in parsed}
    if len(agreements) > 1:
        # Two verdict lines that disagree with each other: the reply
        # does not contain one ruling, and picking either would be
        # the parser voting instead of the judge.
        return None
    agreement = parsed[0][0]
    reason = next((p[1] for p in parsed if p[1]), None)
    support = [s.strip().lower() for s in fields["SUPPORT"].split(",")]
    support = [s for s in support if s]
    if binding and not support:
        return None
    verdict_line = "VERDICT: " + verdicts[0]
    return {
        "agreement": agreement,
        "conclusion": fields["CONCLUSION"],
        "support": support,
        "strongest_counterargument": fields["COUNTERARGUMENT"],
        "verdict_line": verdict_line,
        "verdict_reason": reason,
        "raw_answer_sha256": hashlib.sha256(answer.encode("utf-8")).hexdigest(),
    }


# ---------------------------------------------------------------------------
# The verdict object — labeling baked into its schema.
# ---------------------------------------------------------------------------

def _base_verdict(seat, route, model, binding, run_id, round_judged, status,
                  reason=None, elapsed_s=0.0):
    """Assemble a verdict object in any status. `judge.binding` and
    `judge.contestant` are set HERE, from the run's configuration —
    never from the seat's reply text — because they are the fields a
    reader relies on to know whose vote this is and what it may do;
    letting the judged text supply them would let a reply promote
    itself to a binding operator vote by declaration. Failure statuses
    carry agreement=None (JSON null), never a boolean: a judge that
    could not rule must not be countable as agreeing."""
    return {
        "schema": VERDICT_SCHEMA,
        "judge": {
            "seat": seat,
            "route": route,
            "model": model,
            "role": "judge",
            "binding": bool(binding),
            "contestant": True,
        },
        "run_id": run_id,
        "round_judged": round_judged,
        "status": status,
        "agreement": None,
        "conclusion": None,
        "support": [],
        "strongest_counterargument": None,
        "favored_own_answer": False,
        "verdict_line": None,
        "verdict_reason": None,
        "reason": reason,
        "raw_answer_sha256": None,
        "elapsed_s": round(elapsed_s, 2),
    }


def validate_judge_verdict(verdict):
    """True only when `verdict` carries the mandatory labeling fields
    with the right types. This is the check that keeps an unlabeled or
    mislabeled ruling out of records and renderings: a verdict object
    that lacks `judge.binding` or `judge.contestant` is treated as no
    ruling at all."""
    if not isinstance(verdict, dict):
        return False
    if verdict.get("schema") != VERDICT_SCHEMA:
        return False
    judge = verdict.get("judge")
    if not isinstance(judge, dict):
        return False
    if not isinstance(judge.get("binding"), bool):
        return False
    if judge.get("contestant") is not True:
        return False
    if not judge.get("seat") or not judge.get("route"):
        return False
    if verdict.get("status") not in ("ok", "no_ruling", "judge_unavailable"):
        return False
    return True


def verdict_label(verdict):
    """The one-line label every rendered seat verdict carries:
    'ADVISORY — judged by gemini (a contestant):' (or BINDING under a
    future binding configuration). Built from the verdict's own
    program-set fields, so the label cannot drift from the data."""
    judge = verdict.get("judge") or {}
    kind = "BINDING" if judge.get("binding") else "ADVISORY"
    return f"{kind} — judged by {judge.get('seat')} (a contestant):"


def render_verdict(verdict):
    """Render a verdict for a human, label first, always. There is no
    code path that prints a seat verdict bare: this renderer is the
    only text form, and its first line is the contestant label."""
    label = verdict_label(verdict)
    if verdict.get("status") == "judge_unavailable":
        return f"{label}\njudge unavailable — {verdict.get('reason') or 'no reason given'}"
    if verdict.get("status") != "ok":
        return f"{label}\nno ruling — {verdict.get('reason') or 'the reply contained no parseable ruling'}"
    lines = [
        label,
        verdict.get("verdict_line") or "",
        f"Conclusion: {verdict.get('conclusion')}",
        f"Support: {', '.join(verdict.get('support') or []) or '(none named)'}",
        f"Strongest counterargument: {verdict.get('strongest_counterargument')}",
    ]
    if verdict.get("verdict_reason"):
        lines.append(f"Reason: {verdict['verdict_reason']}")
    if verdict.get("favored_own_answer"):
        lines.append("Note: the judge's own seat is among the supporters — recorded for the bias track record.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# run_judge — the one ask. Called only when someone explicitly asks for
# a ruling; nothing in the ask_* or panel_status paths calls it, which
# is what keeps Decision 4's letter true (see JudgeNotImplicitTests).
# ---------------------------------------------------------------------------

def run_judge(panel, question, rounds, seat="gemini", binding=False,
              run_id=None, timeout_s=300):
    """Ask `seat` for one advisory ruling on a finished panel.

    `panel` is the Panel doing the asking (this function calls back
    into its engines, so the judge ask rides the same configuration —
    scripts, keys, disabled flags — as every other ask). End-of-run by
    design: the whole record is judged in a single ask; per-round
    judging was considered and declined by Samuel (Dec 11, 2026).

    Returns a verdict object in every case — status "ok" with a
    ruling, "no_ruling" when the seat answered but its reply held no
    parseable ruling, or "judge_unavailable" when the seat could not
    be asked at all. Failure verdicts carry agreement=None."""
    run_id = run_id or new_run_id()
    round_judged = None
    if rounds:
        last = rounds[-1]
        if isinstance(last, dict):
            round_judged = last.get("round", len(rounds) - 1)
    route = "api" if seat == "gemini" else "browser"
    model = None

    def unavailable(reason, elapsed_s=0.0):
        return _base_verdict(seat, route, model, binding, run_id,
                             round_judged, "judge_unavailable",
                             reason=reason, elapsed_s=elapsed_s)

    if seat in EXCLUDED_JUDGE_SEATS:
        # The exclusion is enforced here, in code, not left as a note:
        # Perplexity is a cited contestant (a search answerer with the
        # panel's most fragile session), and a caller naming it as
        # judge gets an honest refusal instead of a quiet substitution.
        return unavailable("seat excluded from judge candidacy")
    if seat not in SEATS:
        return unavailable(f"unknown judge seat: {seat}")
    if panel._disabled(seat):
        return unavailable("disabled in config")

    if _latest_answers(rounds) and not consensus_eligible_seats(rounds):
        # Nothing complete to rule on (all truncated/refused/failed):
        # asking a judge anyway invites a ruling manufactured from
        # absences. no_ruling with agreement=None is the honest shape,
        # and no seat call is spent producing it.
        return _base_verdict(
            seat, route, model, binding, run_id, round_judged, "no_ruling",
            reason=("no complete seat answers to judge (every seat is "
                    "incomplete, refused, or failed)"))
    prompt = build_judge_prompt(question, rounds)
    started = time.time()
    try:
        if seat == "gemini":
            # Route pinning: the API engine directly, NOT
            # panel.ask_gemini() — see the module docstring. The model
            # is resolved the same way the engine resolves it, so the
            # verdict records the model that actually judged.
            engine = panel._api_engine()
            model = engine.default_model
            if not model:
                module = engine._load()
                model = getattr(module, "DEFAULT_MODEL", None) if module else None
            res = engine.ask(prompt, timeout_s=timeout_s)
        else:  # chatgpt
            # A fresh chat, so the judge's deliberation neither
            # contaminates nor is contaminated by a contestant thread.
            # Structure checks stand down: the prompt quotes records
            # (VOTE lines included) while requesting a ruling, whose
            # shape parse_judge_verdict judges below.
            res = panel.ask_chatgpt(prompt, new_chat=True, timeout_s=timeout_s,
                                    _check_structure=False)
    except Exception as exc:
        # Engines are built to return failure dicts rather than raise,
        # but a judge ask that raises must still produce an honest
        # verdict object — the caller is waiting on a ruling-shaped
        # answer, not on the engine's internals.
        return unavailable(f"judge ask raised: {exc}", time.time() - started)
    elapsed = time.time() - started

    if not isinstance(res, dict) or res.get("status") != "ok" or not res.get("answer"):
        detail = (res.get("error") or res.get("status") or "no answer") if isinstance(res, dict) else "no answer"
        return unavailable(f"judge seat returned {detail}", elapsed)

    if res.get("truncated"):
        # The judge's own partial is incomplete too: a ruling cut off
        # mid-thought must not enter the record because its VERDICT
        # line happened to survive the cut.
        verdict = _base_verdict(seat, route, model, binding, run_id,
                                round_judged, "no_ruling",
                                reason="the judge's reply was truncated (incomplete)",
                                elapsed_s=elapsed)
        verdict["raw_answer_sha256"] = hashlib.sha256(res["answer"].encode("utf-8")).hexdigest()
        return verdict
    parsed = parse_judge_verdict(res["answer"], binding=binding)
    if parsed is None:
        verdict = _base_verdict(seat, route, model, binding, run_id,
                                round_judged, "no_ruling",
                                reason="the judge's reply contained no parseable ruling",
                                elapsed_s=elapsed)
        # The hash is kept even for a non-ruling: what the seat
        # actually said stays settleable later, which matters when a
        # "no ruling" is disputed.
        verdict["raw_answer_sha256"] = hashlib.sha256(res["answer"].encode("utf-8")).hexdigest()
        return verdict

    named_incomplete = sorted(
        {str(x).lower() for x in (parsed.get("support") or [])}
        & {str(x).lower() for x in _incomplete_seats(rounds)})
    if named_incomplete:
        # Belt behind the prompt's braces: a judge that names an
        # incomplete seat as support ruled on a vote that does not
        # exist, so the ruling is refused whole rather than quietly
        # edited into a different ruling nobody made.
        verdict = _base_verdict(
            seat, route, model, binding, run_id, round_judged, "no_ruling",
            reason=("the judge named incomplete (truncated) seat(s) as "
                    f"support: {', '.join(named_incomplete)}"),
            elapsed_s=elapsed)
        verdict["raw_answer_sha256"] = hashlib.sha256(res["answer"].encode("utf-8")).hexdigest()
        return verdict
    verdict = _base_verdict(seat, route, model, binding, run_id,
                            round_judged, "ok", elapsed_s=elapsed)
    verdict.update(parsed)
    # Self-preference is a property to measure, not a bug to patch:
    # when the judge's own seat is among the supporters it names, the
    # fact is recorded on the verdict so the accumulated track record
    # can show how large the tilt actually is on Samuel's panels.
    verdict["favored_own_answer"] = seat in (parsed.get("support") or [])
    return verdict
