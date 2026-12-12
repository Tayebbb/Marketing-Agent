from dataclasses import asdict
from fractions import Fraction
from operator import ge, le

from .models import CandidateEvidence, CandidateMetrics, Request

SECONDARY_CHECKS = {"<=": le, ">=": ge}


def compute_metrics(request: Request, candidate: CandidateEvidence, cap: int) -> CandidateMetrics:
    outcomes = candidate.outcomes
    spend = candidate.spend_cents
    primary_status = candidate.outcome_status
    primary_value = None
    score = None

    if request.objective == "net_value" and request.outcome_value_cents is None:
        primary_status = "unavailable"
    if primary_status == "confirmed":
        if request.objective == "cost_per_outcome":
            if outcomes:
                primary_value = Fraction(spend, outcomes)
            else:
                primary_status = "unavailable"
        elif request.objective == "max_confirmed_outcomes":
            primary_value = outcomes
        elif request.objective == "net_value":
            margin = request.outcome_value_cents - (request.incentive_cents or 0)
            primary_value = margin * outcomes - spend
        else:
            raise ValueError(f"Unsupported objective {request.objective!r}")

        if spend > 0 and outcomes > 0:
            gain = primary_value if request.objective == "net_value" else outcomes
            score = Fraction(gain, spend)

    rate = None
    meets_limit = None
    if candidate.sec_status == "confirmed":
        rate = Fraction(100 * candidate.sec_num, candidate.sec_den)
        meets_limit = SECONDARY_CHECKS[request.secondary_operator](
            rate, Fraction(str(request.secondary_limit_pct)),
        )

    if primary_status != "confirmed":
        reason = f"primary_{primary_status}"
    elif candidate.sec_status != "confirmed":
        reason = f"secondary_{candidate.sec_status}"
    elif not meets_limit:
        reason = "secondary_limit_failed"
    elif not outcomes:
        reason = "zero_outcomes"
    elif cap <= 0:
        reason = "zero_cap"
    elif spend <= 0:
        reason = "zero_historical_spend"
    elif request.objective == "net_value" and primary_value <= 0:
        reason = "nonpositive_net_value"
    else:
        reason = None

    return CandidateMetrics(
        **asdict(candidate), primary_value=primary_value, primary_status=primary_status,
        secondary_rate_pct=rate, secondary_status=candidate.sec_status, meets_limit=meets_limit,
        cap_cents=cap, fundable=reason is None, exclusion_reason=reason, score=score,
    )
