"""Central eligibility policy: the only place that turns evidence findings into spend authority.

Authority order (see DECISION_AUTHORITY.md):
  1. Authoritative requirements and verified evidence set binding constraints.
  2. Models and humans may only *propose*; a model flag can lower a decision, never raise it.
  3. `decide` below maps every finding to CLEARED / BLOCKED / REVIEW_REQUIRED.
  4. The allocator funds only CLEARED pairs (`Decision.permits_spend`).
"""

import hashlib
import json
import re
from dataclasses import dataclass, field

CLEARED = "CLEARED"
BLOCKED = "BLOCKED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
STATES = (CLEARED, BLOCKED, REVIEW_REQUIRED)


@dataclass(frozen=True)
class PolicyConfig:
    """Business rules that used to be implicit in code. Change them here, test them in test_policy.py."""

    # Sentences that read as a requirement, condition, restriction or pending approval.
    restriction_terms: tuple[str, ...] = (
        r"\bmust\b", r"\bonly\b", r"\bmandatory\b", r"\brequired?\b", r"\brequires\b",
        r"\bneeds?\s+(?:approval|clearance|sign[- ]?off)\b",
        r"\bnot (?:approved|cleared|permitted|allowed|bookable|eligible)\b", r"\bpending\b",
        r"\bprohibit", r"\brestrict", r"\bexclud", r"\bcannot\b", r"\bunless\b", r"\bbegins\b",
        r"\bhold\b", r"\bblocked\b", r"\bprovisional\b", r"\bsign-?off\b",
        r"\bnever (?:previously )?(?:cleared|approved)\b",
        r"\bnot previously (?:cleared|approved)\b",
        r"\b(?:counsel|legal|the agency) advised? against (?:running|using|airing)\b",
        r"\b(?:counsel|legal|the agency) recommends? against (?:running|using|airing)\b",
    )
    # Sentences known to describe capacity, price or generic positive approval, not a creative requirement.
    benign_sentences: tuple[str, ...] = (
        r"\$\s*\d", r"\breservation only\b", r"\bavailab(?:le|ility)\b", r"\bstock\b", r"\bcapacity\b", r"\bappointments?\b",
        r"\bno restrictions?\b", r"\bwithout restrictions?\b",
        r"^(?:signed |current |updated )?(?:placement|spend|operations)? ?(?:approval|clearance|ceiling)\b",
        r"^(?:placement approval|current signed spend clearance|current approved ceiling)\b",
    )
    eligibility_context: tuple[str, ...] = (
        r"\b(?:creative|artwork|asset|footage|copy|approval|clearance|"
        r"sign[- ]?off|legal|headline|visual|frame|image|video|cta)\b",
    )
    unmatched_signal_state: str = REVIEW_REQUIRED
    unknown_mandatory_state: str = REVIEW_REQUIRED
    human_may_clear: frozenset[str] = frozenset({REVIEW_REQUIRED})


DEFAULT_POLICY = PolicyConfig()


@dataclass(frozen=True)
class Signal:
    source_id: str
    sentence: str
    term: str


@dataclass(frozen=True)
class Decision:
    state: str
    permits_spend: bool
    reasons: tuple[str, ...] = ()
    signals: tuple[Signal, ...] = ()
    review_id: str | None = None


def _sentences(text):
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", " ".join((text or "").split())) if part.strip()]


def restriction_signals(source_id, text, policy=DEFAULT_POLICY):
    """Generic, dataset-independent scan of an authoritative text for requirement-like sentences."""
    found = []
    for sentence in _sentences(text):
        if any(re.search(pattern, sentence, re.I) for pattern in policy.benign_sentences):
            continue
        for term in policy.restriction_terms:
            if re.search(term, sentence, re.I):
                found.append(Signal(source_id, sentence, term))
                break
    return tuple(found)


def is_eligibility_restriction(signal, policy=DEFAULT_POLICY):
    """Keep broad request language from turning metric instructions into creative-review gates."""
    if re.search(r"\brecommend\w*\b.*\b(?:test|experiment)\b", signal.sentence, re.I):
        return False
    return any(re.search(pattern, signal.sentence, re.I) for pattern in policy.eligibility_context)


def review_id(case_id, scope_id, ad_id, requirement, evidence_text):
    digest = hashlib.sha256(json.dumps([case_id, scope_id, ad_id, requirement, evidence_text],
                                       ensure_ascii=True).encode()).hexdigest()
    return f"rev_{digest[:16]}"


def legacy_state(status, mandatory):
    """Map the rule-library status to a policy state; unknown mandatory means unresolved."""
    if status == "blocked":
        return BLOCKED
    if status == "cleared":
        return CLEARED
    return REVIEW_REQUIRED if mandatory else CLEARED


def decide(case_id, scope_id, ad_id, finding, signals=(), model_flags=(), resolutions=None,
           policy=DEFAULT_POLICY):
    """Single decision point. BLOCKED is final; model output can only add review reasons."""
    resolutions = resolutions or {}
    state = legacy_state(finding.status, finding.mandatory)
    reasons = []
    if state == BLOCKED:
        return Decision(BLOCKED, False, (f"Binding requirement failed: {finding.requirement}",))
    rule_matched = finding.mandatory
    pending = []
    if state == REVIEW_REQUIRED:
        reasons.append(f"Mandatory requirement not verified: {finding.requirement}")
        pending.append(finding.requirement)
    elif not rule_matched and signals:
        state = policy.unmatched_signal_state
        reasons.append("Authoritative text states a requirement that no deterministic rule evaluates")
        pending.extend(item.sentence for item in signals)
    for flag in model_flags:
        source_id, text = flag if isinstance(flag, tuple) and len(flag) == 2 else (case_id, str(flag))
        if state == CLEARED:
            state = REVIEW_REQUIRED
        reasons.append(f"Model flagged requirement without a deterministic rule: {text}")
        pending.append(f"{source_id}:{text}")
    if state == CLEARED:
        return Decision(CLEARED, True, tuple(reasons))
    rid = review_id(case_id, scope_id, ad_id, finding.requirement + "|" + "|".join(pending),
                    "|".join(item.detail for item in finding.evidence))
    resolution = resolutions.get(rid)
    if resolution and resolution.get("status") == "approved" and state in policy.human_may_clear:
        return Decision(CLEARED, True, (*reasons, f"Human clearance by {resolution['reviewer']}"),
                        tuple(signals), rid)
    if resolution and resolution.get("status") == "rejected":
        return Decision(BLOCKED, False, (*reasons, f"Human rejection by {resolution['reviewer']}"),
                        tuple(signals), rid)
    return Decision(REVIEW_REQUIRED, False, tuple(reasons), tuple(signals), rid)
