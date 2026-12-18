"""Shared answer-provenance contract and delivery-honesty gate.

Why this module exists (Dec 18, 2026 panel review, FIX-084/087/089/
097): every seat had its own classifiers, and the *record* still lied.
A Perplexity fragment with ``delivery_verified=false`` was ``ok`` /
``genuine``; a Gemini answer ending literally at "C) Vote" was ``ok``;
a Gemini-API answer whose entire text was "AGREE WITH CHANGE." was
``ok``.  A caller counting seats by status would have counted all
three as votes.  The panel's decision was not a rewrite of the working
seat detectors -- it was ONE contract gate that every seat output path
must pass before the word ``ok`` may appear in a record:

    auth -> verified send (prompt hash) -> exactly-one bound turn
         -> positive completion -> classification

Seat-specific code still owns DOM selectors and phrase families (only
the seat can know those); this module owns the taxonomy and the honesty
rules that must not drift seat by seat:

* explicit unverified delivery is NEVER ``ok`` and never
  consensus-eligible -- the text is preserved for the driver, named
  ``unverified``, because discarding evidence and counting evidence
  are different mistakes and we refuse both;
* a requested terminal VOTE that is absent, a truncated tail, and a
  conditional ballot that never states its condition are
  ``incomplete``: visible in the record (an actionable objection must
  not vanish because its last line did), but non-voting;
* stubs / boilerplate / walls that somehow arrive wearing ``ok`` are
  demoted here too, so a future seat cannot reintroduce FIX-083/089 by
  forgetting a guard;
* SUSPICIOUS stays eligible (Samuel, settled): padding shape is doubt,
  not proof, and withholding on doubt would lose real answers.  This
  gate must never "improve" that away;
* structural signals are primary, text secondary: text checks here are
  deliberately narrow (requested-structure absence, ballot-shaped
  stubs) and never override a seat's structural refusal/error.

Attestation honesty: a route adapter may attest the stages its own
machinery actually enforces (see panel.py's route attestations, each
with its basis and caveats written down).  An explicit ``False`` or a
missing stage inside a supplied provenance block always wins over an
adapter claim, and a result with NO attestation at all is
``unattested`` -> unverified, never ok.  That is the contract's teeth:
a new seat that emits bare ``ok`` text does not get counted until
someone writes down what its route proves.
"""

import hashlib
import re

# The five contract stages, in order.  A provenance block names each
# one explicitly (True / False / None=unknown) so a record reader can
# see WHICH leg failed instead of re-deriving it from an error string.
CONTRACT_STAGES = ("auth", "verified_send", "bound_turn",
                   "positive_completion", "classification")

# Answer classes / failures that are never an answer, whatever status
# a seat attached.  Kept as data (not scattered ifs) so the corpus
# tests can pin the whole set and a new class is one reviewed line.
_NON_ANSWER_CLASSES = frozenset((
    "auth_wall", "access_blocked", "consent_wall", "ui_stub",
    "stub", "error_boilerplate", "defection", "missing_payload",
    "false_missing_payload", "unverified_missing_payload",
))
_NON_ANSWER_FAILURES = frozenset((
    "seat_ui_stub", "seat_error_boilerplate", "seat_no_answer",
    "delivery_error",
))

# --- requested-VOTE detection -------------------------------------------
# Conservative on purpose.  Consults ABOUT this system discuss "the
# missing VOTE line" at length; a detector that fires on discussion
# would demote correct answers for not obeying an instruction nobody
# gave (the FIX-055 failure direction).  So a vote counts as requested
# only on an instruction shape: a "VOTE: <options>" template, or an
# imperative verb governing VOTE on the same line.  'cast' is
# deliberately absent: the judge prompt says a seat 'cast no vote',
# and a detector that reads that as an instruction would demote
# every ruling for lacking a ballot nobody asked for.
_VOTE_TEMPLATE_RE = re.compile(r"\bVOTE\s*:\s*\S", re.IGNORECASE)
_VOTE_IMPERATIVE_RE = re.compile(
    r"(?im)\b(end|finish|conclude|close|include|provide|state|give|add|"
    r"put|return)\b[^\n]{0,70}?\bVOTE\b")
# An explicit vote in an ANSWER: a line carrying "VOTE: <something>",
# allowing the labels seats actually emit ("C) VOTE:", "**VOTE:**",
# "- Vote:").  "C) Vote" with nothing after it -- the live FIX-087
# truncation -- deliberately does NOT match: a heading is not a vote.
_VOTE_LINE_RE = re.compile(
    r"(?im)^[^\S\n]*(?:[-*•>]|[A-Za-z0-9]+[).])?[^\S\n]*\*{0,2}VOTE\*{0,2}"
    r"\s*:\s*\*{0,2}\s*(\S.*)$")
# Ballot choices seats return bare when the prompt asks for a vote.
# AGREE WITH CHANGE must be tried before AGREE, or the conditional
# form would parse as a plain agreement plus stray words.
_BALLOT_RE = re.compile(
    r"(?is)^\s*(?:VOTE\s*:\s*)?"
    r"(AGREE\s+WITH\s+CHANGE|AGREE|DISAGREE|DONE\s+RIGHT|"
    r"IMPROVEMENTS\s+WORTH\s+BUILDING|REDO\s+NEEDED|REDO|KEEP|MONITOR)"
    r"\b[\s.:;—-]*")
_CONDITIONAL = ("AGREE WITH CHANGE", "DISAGREE", "REDO NEEDED", "REDO",
                "IMPROVEMENTS WORTH BUILDING")


def prompt_sha256(prompt):
    """Hash of the exact prompt text.  The contract's "verified send"
    leg is meaningless unless the record says WHAT was sent; a hash
    does that without copying a (possibly private) brief into every
    seat entry."""
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()


def vote_requested(prompt):
    """True when the prompt instructs a VOTE (see the regex notes:
    instruction shapes only, never mere discussion of votes)."""
    text = prompt or ""
    return bool(_VOTE_TEMPLATE_RE.search(text)
                or _VOTE_IMPERATIVE_RE.search(text))


def _words(text):
    return re.findall(r"[^\W_]+", text or "", flags=re.UNICODE)


def _ballot(answer):
    """(choice, remainder) when the WHOLE answer is ballot-shaped,
    else None.  Short only: a long argument that happens to open with
    "Agree" is an argument, and judging it as a ballot would demote
    substance on a first word."""
    text = (answer or "").strip()
    if not text or len(_words(text)) > 60:
        return None
    match = _BALLOT_RE.match(text)
    if not match:
        return None
    choice = " ".join(match.group(1).upper().split())
    return choice, text[match.end():].strip()


def has_vote(answer):
    """True on an explicit VOTE: line, or a short ballot-shaped answer
    (a genuine bare "AGREE" is a vote -- FIX-089 must not eat it)."""
    if _VOTE_LINE_RE.search(answer or ""):
        return True
    return _ballot(answer) is not None


def incomplete_reason(res, prompt, check_structure=True):
    """Why an ``ok``-shaped result is incomplete, or None.

    Order matters for the judge: ``truncated`` (provider cut the text
    off; withheld from the judge, Samuel Dec 17) is a different record
    fact from ``missing_vote`` (whole prose, no ballot; shown labelled
    non-voting).  Collapsing them would either leak half-arguments or
    hide finished ones.
    """
    answer = res.get("answer") or ""
    if res.get("truncated") is True or res.get("panel_status") == "incomplete":
        return res.get("incomplete_reason") or "truncated"
    finish = str(res.get("finish_reason") or "").upper()
    if finish in ("MAX_TOKENS", "LENGTH", "SAFETY", "RECITATION",
                  "CONTENT_FILTER"):
        return "truncated"
    if not check_structure:
        # Judge asks quote whole records, VOTE lines included, while
        # requesting a RULING -- structure checks against the quoted
        # text would demote rulings for lacking a ballot.  Truncation
        # above still applies; only requested-shape checks stand down.
        return None
    ballot = _ballot(answer)
    if ballot is not None:
        choice, remainder = ballot
        # A conditional ballot is incomplete BY ITS OWN TERMS when the
        # condition is never stated (FIX-089: "AGREE WITH CHANGE." and
        # nothing else).  Two content words is the floor -- "use X"
        # states a change; punctuation and "yes" do not.  A long answer
        # ending in a conditional vote never reaches here (not
        # ballot-shaped), because its change may be stated above.
        if choice in _CONDITIONAL and len(_words(remainder)) < 2:
            return "conditional_ballot_without_condition"
    if vote_requested(prompt) and not has_vote(answer):
        return "missing_vote"
    return None


def _provenance_block(res, prompt, attestation):
    """Merge route attestation with anything the result itself says.

    Precedence is fail-closed: a stage the result explicitly reports
    (its own provenance block, or delivery_verified for the send leg)
    beats the adapter's standing claim, because the result saw THIS
    ask and the adapter only knows the route in general.
    """
    stages = {stage: None for stage in CONTRACT_STAGES}
    basis = None
    if isinstance(attestation, dict):
        for stage in CONTRACT_STAGES:
            if stage in attestation:
                stages[stage] = attestation[stage]
        basis = attestation.get("basis")
    own = res.get("provenance")
    if isinstance(own, dict):
        own_stages = own.get("stages") if isinstance(own.get("stages"), dict) else own
        for stage in CONTRACT_STAGES:
            if stage in own_stages:
                stages[stage] = own_stages[stage]
        basis = own.get("basis") or basis
    if res.get("delivery_verified") is not None:
        stages["verified_send"] = bool(res["delivery_verified"])
    if res.get("truncated") is True:
        stages["positive_completion"] = False
    # Classification is the one stage this gate itself performs, so it
    # is True by construction once the gate has run -- recording it
    # keeps the five legs explicit instead of implied.
    if stages["classification"] is None:
        stages["classification"] = True
    block = {"stages": stages, "prompt_sha256": prompt_sha256(prompt)}
    if basis:
        block["basis"] = basis
    return block


def apply_provenance_gate(res, prompt, attestation=None, check_structure=True):
    """Return a copy of one seat result that obeys the contract.

    Only ``ok`` is ever demoted by text/structure checks: a refusal,
    error, or unavailable already tells the truth, and re-judging it
    here could only manufacture a different lie.  Every result gains
    ``provenance`` and ``consensus_eligible`` so no consumer ever has
    to guess eligibility from status spelling again.
    """
    if not isinstance(res, dict):
        return res
    out = dict(res)
    block = _provenance_block(out, prompt, attestation)
    out["provenance"] = block
    status = out.get("status")
    answer = out.get("answer")
    out["consensus_eligible"] = False
    if status != "ok":
        # Refusals keep their text and their name; they simply never
        # count.  Errors likewise.  Nothing else to decide.
        return out
    if not isinstance(answer, str) or not answer.strip():
        out.update(status="error", panel_status="no_answer",
                   failure=out.get("failure") or "seat_no_answer",
                   error=out.get("error") or "seat reported ok with no answer text")
        return out
    if (out.get("answer_class") in _NON_ANSWER_CLASSES
            or out.get("failure") in _NON_ANSWER_FAILURES):
        out.update(status="error", panel_status="no_answer",
                   error=out.get("error") or (
                       "seat reported ok for a non-answer "
                       f"({out.get('answer_class') or out.get('failure')}); "
                       "the text is preserved, not counted"))
        return out
    stages = block["stages"]
    failed = [s for s in CONTRACT_STAGES if stages[s] is False]
    unknown = [s for s in CONTRACT_STAGES if stages[s] is None]
    # Truncation is a positive_completion failure with its own, more
    # useful name (incomplete), so it is decided below rather than
    # lumped into unverified.
    hard_failed = [s for s in failed if s != "positive_completion"]
    if hard_failed or unknown:
        reason = ("failed: " + ", ".join(hard_failed)) if hard_failed else (
            "unattested: " + ", ".join(unknown))
        out.update(
            status="unverified", panel_status="unverified",
            failure=out.get("failure") or "delivery_unverified",
            unverified_reason=reason,
            error=out.get("error") or (
                f"answer delivery/provenance is unverified ({reason}); "
                "text preserved for the driver, never counted as a vote"))
        # The live FIX-084 record said answer_class=genuine beside
        # delivery_verified=false.  "Genuine" is exactly what was not
        # proven, so the class is corrected, with the seat's original
        # claim kept beside it for diagnosis.
        if out.get("answer_class") == "genuine":
            out["seat_answer_class"] = "genuine"
            out["answer_class"] = "unverified"
        return out
    reason = incomplete_reason(out, prompt, check_structure=check_structure)
    if reason:
        out.update(status="incomplete", panel_status="incomplete",
                   incomplete_reason=reason,
                   error=out.get("error") or (
                       f"answer is incomplete ({reason}); prose preserved "
                       "and visible, but this seat cast no vote"))
        return out
    # Suspicious (padded label / short) reaches here and STAYS eligible
    # by Samuel's settled rule; the warning fields ride along untouched.
    out["consensus_eligible"] = True
    return out


def record_is_eligible(value):
    """Eligibility of one round-record entry, for judge/consensus.

    Records written before this gate have no consensus_eligible field;
    they are judged by the same visible facts (status, delivery flag,
    truncation, class) rather than grandfathered in -- an old
    delivery_verified=false fragment must not become a vote just
    because it was recorded before the fix.  A bare string (hand-made
    record) stays an answer: a human assembling a record is the
    attestation.
    """
    if isinstance(value, str):
        return bool(value.strip())
    if not isinstance(value, dict):
        return False
    if value.get("consensus_eligible") is False:
        return False
    if value.get("status") != "ok":
        return False
    if value.get("delivery_verified") is False:
        return False
    if value.get("truncated") is True or value.get("panel_status") in (
            "incomplete", "unverified", "no_answer"):
        return False
    if value.get("answer_class") in _NON_ANSWER_CLASSES | {"unverified"}:
        return False
    if value.get("failure") in _NON_ANSWER_FAILURES | {"delivery_unverified"}:
        return False
    answer = value.get("answer")
    return isinstance(answer, str) and bool(answer.strip())
