from dataclasses import replace
from datetime import date

from . import config
from .allocator import allocate
from .db import to_cents
from .evidence import EvidenceStore, Snapshot, build_candidates
from .limits import pair_cap, scope_room, select_effective_limit
from .metrics import compute_metrics
from .models import Plan, Request
from .rationale import build_rationale
from .serialize import usd
from .verify import verify_plan


def build_plan(
    request: Request, store: EvidenceStore, *, null_scope_cap_policy: str | None = None,
) -> tuple[Plan, dict]:
    policy = config.NULL_SCOPE_CAP_POLICY if null_scope_cap_policy is None else null_scope_cap_policy
    snapshot = build_candidates(request, store)
    rooms = {
        key: scope_room(scope, request.budget_cents, policy)
        for key, scope in snapshot.scopes.items()
    }
    null_scopes = sorted(
        scope.scope_id for scope in snapshot.scopes.values()
        if scope.eligible and scope.max_spend_cents is None
    )
    limits, limit_decisions, metrics = {}, [], []
    for candidate in snapshot.candidates:
        key = candidate.scope_id, candidate.ad_id
        limit, decisions = select_effective_limit(store.limits.get(key, []), request.as_of)
        limits[key] = limit
        limit_decisions.append({
            "scope_id": key[0], "ad_id": key[1], "effective": limit, "rows": decisions,
        })
        cap = pair_cap(snapshot.scopes[key[0]], limit, request.budget_cents, policy)
        metrics.append(compute_metrics(request, candidate, cap))

    allocator_decisions = []
    allocations = allocate(request, metrics, rooms, decisions=allocator_decisions)
    references, source_dates = cite_evidence(request, snapshot, limit_decisions, null_scopes)
    flags = []
    if null_scopes:
        flags.append("uncapped_scope")
    if snapshot.ties:
        flags.append("same_date_report_tie")
    plan = Plan(
        allocations, request.budget_cents - sum(item.cents for item in allocations),
        metrics, [], [], references, "", flags,
    )
    plan = replace(plan, rationale=build_rationale(request, plan, policy, limits))
    verdict = verify_plan(request, plan, snapshot, store, limits, source_dates, policy)
    original_verdict = verdict
    tools = ["build_candidates", "select_effective_limit", "compute_metrics", "allocate",
             "cite_evidence", "build_rationale", "verify_plan"]
    if not verdict.ok:
        plan = replace(
            plan, allocations=[], unallocated_cents=request.budget_cents,
            flags=[*plan.flags, "verification_failed"],
        )
        plan = replace(plan, rationale=build_rationale(request, plan, policy, limits))
        verdict = verify_plan(request, plan, snapshot, store, limits, source_dates, policy)
        tools.extend(["conservative_fallback", "build_rationale", "verify_plan"])

    trace = {
        "request": request,
        "tool_calls": tools,
        "constraints": {
            "budget_cents": request.budget_cents, "secondary_operator": request.secondary_operator,
            "secondary_limit_pct": request.secondary_limit_pct, "scope_room_cents": rooms,
            "null_scope_cap_policy": policy, "parsed": [],
        },
        "evidence": {
            "scopes": list(snapshot.scopes.values()),
            "deliveries": [dict(row) for row in snapshot.deliveries.values()],
            "excluded_deliveries": snapshot.excluded_deliveries,
            "outcome_picks": snapshot.outcomes, "secondary_picks": snapshot.secondary,
            "limits": limit_decisions, "refs": references, "source_dates": source_dates,
        },
        "flags": plan.flags,
        "assumptions": ["A1"] if null_scopes else [],
        "null_cap_scope_ids": null_scopes,
        "a2_same_date_ties": snapshot.ties,
        "a2_same_date_tie_count": len(snapshot.ties),
        "metrics": metrics,
        "allocator_decisions": allocator_decisions,
        "allocations": plan.allocations,
        "unallocated_cents": plan.unallocated_cents,
        "verifier": verdict,
        "initial_verifier": original_verdict,
        "usage": {"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0},
    }
    return plan, trace


def cite_evidence(
    request: Request, snapshot: Snapshot, limit_decisions: list[dict], null_scopes: list[str],
) -> tuple[list[dict], dict[str, date | None]]:
    refs = []
    dates = {}

    def cite(source_id: str, detail: str, visible_on: date | None = None) -> None:
        if source_id not in dates:
            refs.append({"source_id": source_id, "detail": detail})
            dates[source_id] = visible_on

    cite(
        request.case_id,
        f"${usd(request.budget_cents):,} remaining. {request.secondary_metric} "
        f"{request.secondary_operator} {request.secondary_limit_pct:g}%.",
    )
    used_scopes = {candidate.scope_id for candidate in snapshot.candidates}
    for scope_id in sorted(used_scopes | set(null_scopes)):
        scope = snapshot.scopes[scope_id]
        if scope.max_spend_cents is None:
            cite(scope_id, "no scope cap recorded; provisional A1")
        else:
            cite(scope_id, f"Eligible placement with ${usd(scope.max_spend_cents):,} shared scope capacity.")

    for delivery_id, row in sorted(snapshot.deliveries.items()):
        cite(
            delivery_id, f"{row['ad_id']} in {row['scope_id']} spent ${usd(to_cents(row['spend_usd'])):,}.",
            date.fromisoformat(row["delivery_date"]),
        )
        outcome = snapshot.outcomes.get(delivery_id)
        if outcome is not None:
            detail = (f"{outcome.value} confirmed {request.success_event} for {delivery_id}."
                      if outcome.status == "confirmed"
                      else f"{request.success_event} pending for {delivery_id}.")
            cite(outcome.report_id, detail, outcome.reported_on)
        secondary = snapshot.secondary.get(delivery_id)
        if secondary is not None:
            if secondary.status == "confirmed":
                numerator, denominator = secondary.value
                detail = f"{request.secondary_metric} for {delivery_id}: {numerator} of {denominator}."
            else:
                detail = f"{request.secondary_metric} {secondary.status} for {delivery_id}."
            cite(secondary.report_id, detail, secondary.reported_on)

    for decision in limit_decisions:
        limit = decision["effective"]
        if limit.limit_id is None:
            continue
        selected = next(row for row in decision["rows"] if row["decision"] == "selected")
        if limit.remaining_capacity == 0:
            detail = "Effective operations record shows zero remaining capacity."
        elif limit.max_spend_cents is None:
            detail = "Effective operations record has no dollar cap."
        else:
            detail = f"Effective ad spend cap is ${usd(limit.max_spend_cents):,}."
        cite(limit.limit_id, detail, date.fromisoformat(max(selected["reported_on"], selected["effective_on"])))

    for source_id, row in sorted(snapshot.funnel.items()):
        cite(
            source_id, f"Funnel evidence for {row['delivery_id']} records {row['event']} at cutoff.",
            date.fromisoformat(row["reported_on"]),
        )
    return refs, dates
