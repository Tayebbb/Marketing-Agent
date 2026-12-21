from dataclasses import asdict, replace
from datetime import date
from fractions import Fraction
from math import floor
import re

from . import config
from .allocator import allocate, allocate_portfolio, booking_value, projected_outcomes
from .constraints import booking_rules, parse_limit_note, parse_question, value_override
from .db import to_cents
from .eligibility import findings, requested_test
from .evidence import EvidenceStore, Snapshot, build_candidates, latest_visible
from .limits import pair_cap, scope_room, select_effective_limit
from .m3 import add_m3
from .metrics import compute_metrics
from .models import ConstraintKind, Plan, Request, SecondaryBound
from .rationale import build_rationale
from .serialize import usd
from .verify import verify_plan
from .verify_independent import verify_independent


def extract_requirement_flags(request, candidates, store, extractor):
    """Make one bounded extraction call per case, with source metadata set outside the model."""
    from .requirements import extract_sources, model_flags as flags_from_requirements

    pairs = {(candidate.scope_id, candidate.ad_id) for candidate in candidates}
    sources = {
        request.case_id: {
            "text": request.question,
            "authority": "request",
            "effective_date": request.as_of.isoformat(),
        }
    }
    targets = {request.case_id: set(pairs)}
    for pair in sorted(pairs):
        _, decisions = select_effective_limit(store.limits.get(pair, ()), request.as_of)
        selected = next((row for row in decisions if row["decision"] == "selected"), None)
        if selected is None:
            continue
        authority = "signed_clearance" if re.search(
            r"\bsigned\b.{0,60}\bclearance\b|\bclearance\b.{0,60}\bsigned\b",
            selected["reason"], re.I,
        ) else "ad_limit"
        sources[selected["limit_id"]] = {
            "text": selected["reason"],
            "authority": authority,
            "effective_date": selected["effective_on"],
        }
        targets.setdefault(selected["limit_id"], set()).add(pair)

    if sum(len(item["text"]) for item in sources.values()) > 60_000:
        raise ValueError(f"{request.case_id}: requirement extraction input exceeds 60000 characters")
    extracted, rejected = extract_sources(extractor, sources)
    flags = {pair: [] for pair in pairs}
    for source_id, quote in flags_from_requirements(extracted):
        for pair in targets.get(source_id, ()):
            flags[pair].append((source_id, quote))
    if rejected:
        affected = set()
        for item in rejected:
            affected.update(targets.get(item.get("source_id"), ()))
        if not affected:
            affected = pairs
        for pair in affected:
            flags[pair].append((request.case_id, "Requirement extraction did not validate; manual review required."))
    return flags, [asdict(item) for item in extracted], rejected


def build_plan(
    request: Request, store: EvidenceStore, *, null_scope_cap_policy: str | None = None,
    artwork: list[dict] | None = None, requirement_extractor=None, model_flags=None,
) -> tuple[Plan, dict]:
    policy = config.NULL_SCOPE_CAP_POLICY if null_scope_cap_policy is None else null_scope_cap_policy
    snapshot = build_candidates(request, store)
    extracted_requirements, extraction_rejections = [], []
    if requirement_extractor is not None and model_flags is not None:
        raise ValueError("Pass either requirement_extractor or precomputed model_flags, not both")
    if requirement_extractor is not None:
        model_flags, extracted_requirements, extraction_rejections = extract_requirement_flags(
            request, snapshot.candidates, store, requirement_extractor,
        )
    model_flags = {
        pair: tuple(tuple(flag) if isinstance(flag, list) else flag for flag in flags)
        for pair, flags in (model_flags or {}).items()
    }
    clearance = findings(
        request, snapshot.candidates, {key: {"scope_id": key, "eligible": scope.eligible}
                                       for key, scope in snapshot.scopes.items()},
        store.ads, store.limits, store.segments, artwork, model_flags=model_flags,
    ) if artwork is not None else {}
    rooms = {
        key: scope_room(scope, request.budget_cents, policy)
        for key, scope in snapshot.scopes.items()
    }
    null_scopes = sorted(
        scope.scope_id for scope in snapshot.scopes.values()
        if scope.eligible and scope.max_spend_cents is None
    )
    limits, limit_decisions, metrics = {}, [], []
    directives = parse_question(request)
    for candidate in snapshot.candidates:
        key = candidate.scope_id, candidate.ad_id
        limit, decisions = select_effective_limit(store.limits.get(key, []), request.as_of)
        limits[key] = limit
        limit_decisions.append({
            "scope_id": key[0], "ad_id": key[1], "effective": limit, "rows": decisions,
        })
        selected = next((row for row in decisions if row["decision"] == "selected"), None)
        if selected is not None:
            directives.extend(parse_limit_note(selected))

    minimum_outcomes = max(
        (item.params["count"] for item in directives
         if item.kind == ConstraintKind.MIN_CONFIRMED_OUTCOMES), default=0,
    )
    secondary_floor = max(
        (Fraction(item.params["limit_pct"]) for item in directives
         if item.kind == ConstraintKind.SECONDARY_FLOOR), default=None,
    )
    audits = [item for item in directives if item.kind == ConstraintKind.ADDITIONAL_SECONDARY_LIMIT]
    bounds = resolve_bounds(request, directives, snapshot, store, secondary_floor)
    extra_reports = {}
    for candidate in snapshot.candidates:
        key = candidate.scope_id, candidate.ad_id
        limit = limits[key]
        cap = pair_cap(snapshot.scopes[key[0]], limit, request.budget_cents, policy)
        metric = compute_metrics(
            request, candidate, cap, value_override=value_override(key, directives, request.as_of),
            minimum_outcomes=minimum_outcomes, secondary_floor=secondary_floor,
            secondary_bound=bounds.get(key),
        )
        for audit in audits:
            name = audit.params["metric"]
            picks = [
                latest_visible(store.secondary.get((delivery, name), []), request.as_of,
                               "secondary", snapshot.ties)
                for delivery in candidate.delivery_ids
            ]
            for report in picks:
                if report is not None:
                    extra_reports[report.report_id] = (name, report)
            if any(report is None or report.status != "confirmed" for report in picks) or sum(
                report.value[0] for report in picks
            ) > audit.params["max_count"]:
                if metric.fundable:
                    metric = replace(metric, fundable=False, exclusion_reason="separate_audit_failed")
        if key in clearance and not clearance[key].permits_spend:
            metric = replace(metric, fundable=False, exclusion_reason=f"creative_{clearance[key].status}")
        metrics.append(metric)

    rules = booking_rules(request, set(limits), directives)
    allocator_decisions = []
    portfolio = next((item for item in directives if item.kind == ConstraintKind.FIXED_PORTFOLIO), None)
    if portfolio:
        allocations = allocate_portfolio(request, metrics, snapshot.scopes, rooms,
                                         portfolio.params, allocator_decisions)
    else:
        allocations = allocate(request, metrics, rooms, decisions=allocator_decisions, rules=rules)
    references, source_dates = cite_evidence(request, snapshot, limit_decisions, null_scopes)
    for result in clearance.values():
        if not result.mandatory:
            continue
        for source in result.evidence:
            reference = source.reference()
            if reference not in references:
                references.append(reference)
            source_dates.setdefault(source.source_id, None)
    for source_id, (name, report) in sorted(extra_reports.items()):
        if source_id not in source_dates:
            references.append({
                "source_id": source_id,
                "detail": f"Separate {name} audit: {report.value if report.value is not None else report.status}.",
            })
            source_dates[source_id] = report.reported_on
    secondary_bounds = [
        {"scope_id": metric.scope_id, "ad_id": metric.ad_id, "report_ids": metric.secondary_report_ids,
         "best_rate_pct": bound.best_case_pct, "worst_rate_pct": bound.worst_case_pct,
         "passes_bound": bound.meets_limit is True,
         "additional_count_allowed": bound.max_additional_tolerable, "status": "pending"}
        for metric in metrics if (bound := metric.secondary_bound) is not None
    ]
    if secondary_bounds:
        references[0]["detail"] += " Request supplies the fixed-cohort audit counts for authorization."
    flags = []
    if null_scopes:
        flags.append("uncapped_scope")
    if snapshot.ties:
        flags.append("same_date_report_tie")
    plan = Plan(
        allocations, request.budget_cents - sum(item.cents for item in allocations),
        metrics, [], [], references, "", flags,
    )
    strategy = describe_decision_rules(request, plan, rules, secondary_bounds, portfolio)
    plan = replace(plan, rationale=" ".join([build_rationale(request, plan, policy, limits), *strategy]))
    if config.CURRENT_MILESTONE >= 3:
        plan = add_m3(request, plan, snapshot, store, directives, limit_decisions, source_dates, rooms)
    if artwork is not None:
        conditions = [
            f"For {item.ad_id} in {item.scope_id}, "
            f"{clearance[item.scope_id, item.ad_id].condition}"
            for item in plan.allocations if clearance[item.scope_id, item.ad_id].condition
        ]
        plan = replace(plan, rationale=" ".join([plan.rationale, *conditions]),
                       comparisons=[requested_test(request, item) if item.get("status") == "proposed" else item
                                    for item in plan.comparisons])
    verdict = verify_plan(request, plan, snapshot, store, limits, source_dates, policy, clearance=clearance)
    original_verdict = verdict
    tools = ["build_candidates", "parse_question", "select_effective_limit", "parse_limit_note",
             "compute_metrics", "allocate",
             "cite_evidence", "build_rationale", "find_comparisons", "build_proposal",
             "pick_creative", "verify_plan"]
    if not verdict.ok:
        plan = replace(
            plan, allocations=[], unallocated_cents=request.budget_cents,
            flags=[*plan.flags, "verification_failed"],
        )
        plan = replace(plan, rationale=build_rationale(request, plan, policy, limits))
        verdict = verify_plan(request, plan, snapshot, store, limits, source_dates, policy, clearance=clearance)
        tools.extend(["conservative_fallback", "build_rationale", "verify_plan"])
    independent_verdict = verify_independent(
        request, plan, store.directory, policy=policy, milestone=config.CURRENT_MILESTONE, artwork=artwork,
        observed_source_ids=set(source_dates),
    )
    tools.append("verify_independent")

    trace = {
        "request": request,
        "tool_calls": tools,
        "constraints": {
            "budget_cents": request.budget_cents, "secondary_operator": request.secondary_operator,
            "secondary_limit_pct": request.secondary_limit_pct, "scope_room_cents": rooms,
            "null_scope_cap_policy": policy, "parsed": directives,
            "minimum_outcomes": minimum_outcomes, "secondary_floor": secondary_floor,
            "max_allocations": rules.max_allocations, "reserve_cents": rules.reserve_cents,
            "round_projection": rules.round_projection, "min_projected": rules.min_projected,
            "secondary_bounds": secondary_bounds,
            "blocks_only": rules.blocks_only,
            "shared_ad_ids": sorted(rules.shared_ad_ids), "shared_cap_cents": rules.shared_cap_cents,
            "fixed_prices": [
                {"scope_id": scope, "ad_id": ad, "amount_cents": amount}
                for (scope, ad), amount in sorted(rules.fixed_prices.items())
            ],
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
        "comparisons": plan.comparisons,
        "creative_recommendations": plan.creative_recs,
        "allocator_decisions": allocator_decisions,
        "allocations": plan.allocations,
        "unallocated_cents": plan.unallocated_cents,
        "verifier": verdict,
        "initial_verifier": original_verdict,
        "independent_verifier": independent_verdict,
        "evidence_coverage": independent_verdict.coverage,
        "usage": {"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0},
        "m7_requirements": extracted_requirements,
        "m7_requirement_rejections": extraction_rejections,
        "m7_model_flags": [
            {"scope_id": scope, "ad_id": ad, "flags": [list(flag) for flag in flags]}
            for (scope, ad), flags in model_flags.items() if flags
        ],
    }
    if artwork is not None:
        trace["eligibility"] = [{"scope_id": scope, "ad_id": ad, "finding": result}
                                for (scope, ad), result in clearance.items()]
    return plan, trace


def resolve_bounds(request, directives, snapshot, store, secondary_floor) -> dict:
    result = {}
    for item in directives:
        if item.kind != ConstraintKind.SECONDARY_BOUND:
            continue
        data = item.params
        denominator = data["denominator"]
        candidates = [
            candidate for candidate in snapshot.candidates
            if candidate.sec_status == "pending" and len(candidate.delivery_ids) == 1
            and any(
                row["report_id"] in candidate.secondary_report_ids and row["denominator"] == denominator
                for row in store.secondary.get((candidate.delivery_ids[0], request.secondary_metric), [])
            )
        ]
        if len(candidates) != 1:
            continue
        low = Fraction(100 * data["numerator"], denominator)
        high = Fraction(100 * (data["numerator"] + data["unresolved"]), denominator)
        limit = Fraction(str(request.secondary_limit_pct))
        if request.secondary_operator == "<=":
            best, worst = low, high
            meets = True if high <= limit else False if low > limit else None
            max_additional = floor(limit * denominator / 100) - data["numerator"]
        else:
            best, worst = high, low
            meets = True if low >= limit else False if high < limit else None
            max_additional = data["unresolved"] if high >= limit else None
        if secondary_floor is not None and low < secondary_floor:
            meets = False if high < secondary_floor or meets is False else None
        candidate = candidates[0]
        result[candidate.scope_id, candidate.ad_id] = SecondaryBound(best, worst, max_additional, meets)
    return result


def describe_decision_rules(request, plan, rules, secondary_bounds, portfolio) -> list[str]:
    notes = []
    if rules.reserve_cents:
        notes.append(f"Hold ${usd(rules.reserve_cents):,} in reserve as requested.")
    if rules.shared_cap_cents is not None:
        notes.append(
            f"The latest visible shared cap is ${usd(rules.shared_cap_cents):,} "
            f"across {', '.join(sorted(rules.shared_ad_ids))}."
        )
    if portfolio:
        notes.append("Compare whole, nonoverlapping signed booking options on their specified projected counts.")
    elif rules.fixed_prices:
        notes.append("Compare the total objective value of complete eligible bookings at their signed prices.")
    if rules.round_projection:
        metrics = {(metric.scope_id, metric.ad_id): metric for metric in plan.metrics}
        for item in plan.allocations:
            metric = metrics[item.scope_id, item.ad_id]
            units = projected_outcomes(metric, item.cents)
            note = f"{item.ad_id} projects {units} whole qualifying outcomes at its booked price."
            if request.objective == "net_value":
                gain = booking_value(request, metric, item.cents, True)
                note += f" Projected net value is ${usd(gain):,}."
            notes.append(note)
    for bound in secondary_bounds:
        notes.append(
            f"The pending audit for {bound['ad_id']} has a best case of {float(bound['best_rate_pct']):g}% "
            f"and a worst case of {float(bound['worst_rate_pct']):g}% against "
            f"{request.secondary_operator} {request.secondary_limit_pct:g}%."
        )
        if bound["additional_count_allowed"] is not None:
            notes.append(f"The bound permits {bound['additional_count_allowed']} additional counted events.")
    return notes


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
