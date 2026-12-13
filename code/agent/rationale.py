from collections import Counter

from .models import EffectiveLimit, Plan, Request
from .serialize import usd

OBJECTIVE_TEXT = {
    "cost_per_outcome": "lowest cost per confirmed outcome",
    "max_confirmed_outcomes": "most confirmed outcomes per dollar",
    "net_value": "highest positive net value per dollar",
}
EXCLUSIONS = {
    "primary_pending": "pending outcomes",
    "primary_unavailable": "an unavailable primary metric",
    "secondary_pending": "a pending secondary report",
    "secondary_unavailable": "an unavailable secondary metric",
    "secondary_limit_failed": "a missed secondary limit",
    "zero_outcomes": "zero confirmed outcomes",
    "below_min_outcomes": "too few confirmed outcomes",
    "separate_audit_failed": "a separate audit that failed or was unavailable",
    "zero_cap": "zero booking capacity",
    "zero_historical_spend": "zero historical spend",
    "nonpositive_net_value": "nonpositive net value",
    "creative_blocked": "a blocking creative restriction",
    "creative_unknown": "mandatory creative clearance not established",
}


def build_rationale(
    request: Request, plan: Plan, policy: str, limits: dict[tuple[str, str], EffectiveLimit],
) -> str:
    funded = sum(allocation.cents for allocation in plan.allocations)
    objective = OBJECTIVE_TEXT[request.objective]
    guardrail = f"{request.secondary_metric} {request.secondary_operator} {request.secondary_limit_pct:g}%"
    if funded:
        booking = (
            f"Allocate ${usd(funded):,} of ${usd(request.budget_cents):,} across "
            f"{len(plan.allocations)} placements ranked by {objective}. "
            f"Each funded placement meets {guardrail} at the cutoff."
        )
    else:
        booking = (
            f"Keep the ${usd(request.budget_cents):,} budget unallocated. "
            f"No placement is funded under the objective of {objective} and the {guardrail} limit."
        )
    clauses = [booking]
    for allocation in plan.allocations:
        limit = limits.get((allocation.scope_id, allocation.ad_id))
        if limit and limit.remaining_capacity:
            clauses.append(
                f"{limit.limit_id} records {limit.remaining_capacity} remaining operational units "
                f"for {allocation.ad_id} in {allocation.scope_id}."
            )
    exclusions = Counter(metric.exclusion_reason for metric in plan.metrics if metric.exclusion_reason)
    if exclusions:
        summary = ", ".join(f"{exclusions[reason]} with {EXCLUSIONS[reason]}" for reason in sorted(exclusions))
        clauses.append(f"Eligible placements excluded from funding include {summary}.")
    if plan.unallocated_cents:
        amount = usd(plan.unallocated_cents)
        if any(reason.endswith("_pending") for reason in exclusions):
            unlock = "Revisit when pending reports settle and establish a qualifying result"
        elif plan.allocations or "zero_cap" in exclusions:
            unlock = "More approved capacity could support additional booking on qualifying placements"
        else:
            unlock = "Revisit when eligible placements have qualifying outcomes and meet the secondary limit"
        clauses.append(f"${amount:,} remains available. {unlock}.")
    if "uncapped_scope" in plan.flags:
        if policy == "uncapped":
            clauses.append("Under provisional A1, a scope with no recorded cap is bounded by its ad limits and budget.")
        else:
            clauses.append("Under the alternate A1 policy, scopes with no recorded cap receive zero capacity.")
    if "verification_failed" in plan.flags:
        clauses.append("The initial allocation failed verification and requires review.")
    return " ".join(clauses)
