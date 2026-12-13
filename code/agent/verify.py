from collections import Counter
from datetime import date
from fractions import Fraction

from . import config
from .evidence import EvidenceStore, Snapshot
from .limits import pair_cap, scope_room
from .models import EffectiveLimit, Plan, Request, VerifyResult


def verify_plan(
    request: Request, plan: Plan, snapshot: Snapshot, store: EvidenceStore,
    limits: dict[tuple[str, str], EffectiveLimit], source_dates: dict[str, date | None],
    policy: str, *, milestone: int = config.CURRENT_MILESTONE,
    observed_source_ids: set[str] | None = None,
    clearance: dict | None = None,
) -> VerifyResult:
    errors = []
    valid_allocations = [
        allocation for allocation in plan.allocations
        if type(allocation.cents) is int and allocation.cents > 0
    ]
    if len(valid_allocations) != len(plan.allocations):
        errors.append("Allocations must be positive integer cents")
    if type(plan.unallocated_cents) is not int or plan.unallocated_cents < 0:
        errors.append("Unallocated budget must be nonnegative integer cents")
    elif sum(item.cents for item in valid_allocations) + plan.unallocated_cents != request.budget_cents:
        errors.append("Allocated and unallocated cents do not reconcile to the original budget")

    by_pair = {(metric.scope_id, metric.ad_id): metric for metric in plan.metrics}
    expected_pairs = {(item.scope_id, item.ad_id) for item in snapshot.candidates}
    if set(by_pair) != expected_pairs or len(by_pair) != len(plan.metrics):
        errors.append("Decision metrics do not cover each eligible campaign pair exactly once")
    by_scope = Counter()
    seen_pairs = set()
    for allocation in valid_allocations:
        key = allocation.scope_id, allocation.ad_id
        if key in seen_pairs:
            errors.append(f"Duplicate allocation {key}")
        seen_pairs.add(key)
        scope = snapshot.scopes.get(allocation.scope_id)
        ad = store.ads.get(allocation.ad_id)
        metric = by_pair.get(key)
        if clearance and key in clearance and not clearance[key].permits_spend:
            errors.append(f"Creative clearance prohibits allocation {key}: {clearance[key].status}")
        if scope is None or not scope.eligible or scope.case_id != request.case_id:
            errors.append(f"Ineligible allocation {key}")
        if ad is None or ad["ad_source"] != "campaign" or ad["campaign_id"] != request.campaign_id:
            errors.append(f"Allocation uses a non-campaign ad {key}")
        if metric is None or not (
            metric.fundable and metric.primary_status == "confirmed"
            and (metric.secondary_status == "confirmed" or metric.secondary_bound is not None)
            and metric.meets_limit is True and metric.outcomes and metric.outcomes > 0
            and metric.score is not None and metric.score > 0
        ):
            errors.append(f"Unfundable allocation {key}")
        if scope is not None and key in limits:
            if allocation.cents > pair_cap(scope, limits[key], request.budget_cents, policy):
                errors.append(f"Pair cap exceeded for {key}")
        else:
            errors.append(f"Pair cap is missing for {key}")
        by_scope[allocation.scope_id] += allocation.cents
    for scope_id, spent in by_scope.items():
        if scope_id in snapshot.scopes and spent > scope_room(
            snapshot.scopes[scope_id], request.budget_cents, policy,
        ):
            errors.append(f"Shared scope capacity exceeded for {scope_id}")

    for reference in plan.evidence_refs:
        if not isinstance(reference, dict) or not all(
            isinstance(reference.get(key), str) and reference[key].strip()
            and "\n" not in reference[key] and "\r" not in reference[key]
            for key in ("source_id", "detail")
        ):
            errors.append("Evidence reference has invalid fields")
            continue
        source_id = reference["source_id"]
        if observed_source_ids is not None and source_id not in observed_source_ids:
            errors.append(f"Cited ID was not retrieved by this case: {source_id}")
        if source_id not in source_dates:
            errors.append(f"Cited ID does not exist in the selected evidence: {source_id}")
        elif source_dates[source_id] is not None and source_dates[source_id] > request.as_of:
            errors.append(f"Cited ID was unavailable at the cutoff: {source_id}")

    check_metric_schema(request, plan, errors)
    if not isinstance(plan.comparisons, list) or not isinstance(plan.creative_recs, list):
        errors.append("Comparison and creative fields must be arrays")
    elif milestone <= 2 and (plan.comparisons or plan.creative_recs):
        errors.append("Comparisons and creative recommendations must be empty through M2")
    if not isinstance(plan.rationale, str) or not plan.rationale.strip():
        errors.append("Rationale must be nonempty text")
    return VerifyResult(not errors, errors, [])


def check_metric_schema(request: Request, plan: Plan, errors: list[str]) -> None:
    statuses = {"confirmed", "pending", "unavailable"}
    for metric in plan.metrics:
        tag = f"{metric.scope_id}/{metric.ad_id}"
        if metric.primary_status not in statuses or metric.secondary_status not in statuses:
            errors.append(f"Unknown metric status for {tag}")
        primary_type = int if request.objective == "max_confirmed_outcomes" else (int, Fraction)
        if metric.primary_status == "confirmed":
            if not isinstance(metric.primary_value, primary_type):
                errors.append(f"Confirmed primary value has the wrong type for {tag}")
        elif metric.primary_value is not None:
            errors.append(f"Unsettled primary value must be null for {tag}")
        if metric.secondary_status == "confirmed":
            if not isinstance(metric.secondary_rate_pct, Fraction) or type(metric.meets_limit) is not bool:
                errors.append(f"Confirmed secondary fields have the wrong type for {tag}")
            if (type(metric.sec_num) is not int or type(metric.sec_den) is not int
                    or not 0 <= metric.sec_num <= metric.sec_den or metric.sec_den == 0):
                errors.append(f"Confirmed secondary counts are invalid for {tag}")
        elif metric.secondary_status == "pending" and metric.secondary_bound is not None:
            if metric.secondary_rate_pct is not None or metric.meets_limit is not metric.secondary_bound.meets_limit:
                errors.append(f"Invalid bounded pending result for {tag}")
        elif metric.secondary_rate_pct is not None or metric.meets_limit is not None:
            errors.append(f"Unsettled secondary fields must be null for {tag}")
