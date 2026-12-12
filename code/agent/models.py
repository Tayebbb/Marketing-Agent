from dataclasses import dataclass
from datetime import date
from enum import Enum
from fractions import Fraction


@dataclass(frozen=True)
class Request:
    case_id: str
    campaign_id: str
    question: str
    as_of: date
    decision_deadline: date | None
    budget_cents: int
    objective: str
    success_event: str
    outcome_value_cents: int | None
    incentive_cents: int | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: float


@dataclass(frozen=True)
class Scope:
    scope_id: str
    case_id: str
    eligible: bool
    max_spend_cents: int | None
    dims: dict[str, str | None]


@dataclass(frozen=True)
class ReportPick:
    report_id: str
    value: int | tuple[int, int] | None
    reported_on: date
    settles_on: date | None
    status: str


@dataclass(frozen=True)
class CandidateEvidence:
    scope_id: str
    ad_id: str
    delivery_ids: list[str]
    spend_cents: int
    outcomes: int | None
    outcome_status: str
    outcome_report_ids: list[str]
    sec_num: int | None
    sec_den: int | None
    sec_status: str
    secondary_report_ids: list[str]


@dataclass(frozen=True)
class EffectiveLimit:
    limit_id: str | None
    max_spend_cents: int | None
    remaining_capacity: int | None
    reason: str
    kind: str


class ConstraintKind(str, Enum):
    MIN_CONFIRMED_OUTCOMES = "min_confirmed_outcomes"
    AT_MOST_N_ALLOCATIONS = "at_most_n_allocations"
    FULL_BUDGET_ALTERNATIVES = "full_budget_alternatives"
    INDIVISIBLE_BLOCK = "indivisible_block"
    PER_AD_VALUE_OVERRIDE = "per_ad_value_override"
    PROJECTION_FLOOR = "projection_floor"
    TEST_REQUEST = "test_request"
    CREATIVE_FOLLOWUP_IF_ZERO = "creative_followup_if_zero"
    PEER_IDEA_REQUEST = "peer_idea_request"
    SECONDARY_FLOOR = "secondary_floor"
    EXCLUDE = "exclude"
    RESERVE = "reserve"
    REPORT_FIELD = "report_field"


@dataclass(frozen=True)
class Constraint:
    kind: ConstraintKind
    params: dict
    source: str
    source_id: str
    span: str
    confidence: str
    parser: str


@dataclass(frozen=True)
class CandidateMetrics(CandidateEvidence):
    # USD metrics remain in cents until serialization.
    primary_value: Fraction | int | None
    primary_status: str
    secondary_rate_pct: Fraction | None
    secondary_status: str
    meets_limit: bool | None
    cap_cents: int
    fundable: bool
    exclusion_reason: str | None
    score: Fraction | None


@dataclass(frozen=True)
class Allocation:
    scope_id: str
    ad_id: str
    cents: int


@dataclass(frozen=True)
class Plan:
    allocations: list[Allocation]
    unallocated_cents: int
    metrics: list[CandidateMetrics]
    comparisons: list[dict]
    creative_recs: list[dict]
    evidence_refs: list[dict]
    rationale: str
    flags: list[str]


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    errors: list[str]
    warnings: list[str]
