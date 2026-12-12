import csv
import json
from fractions import Fraction
from pathlib import Path
from typing import Iterable

from .models import CandidateMetrics, Plan, Request

HEADER = (
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
)


def compact_json(value: list[dict]) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def usd(cents: int | Fraction) -> int | float:
    rounded = round(cents)
    return rounded // 100 if rounded % 100 == 0 else rounded / 100


def metric_row(request: Request, metric: CandidateMetrics) -> dict:
    count_metric = request.objective == "max_confirmed_outcomes"
    primary = metric.primary_value
    row = {
        "ad_variant_id": metric.ad_id,
        "scope": {"scope_id": metric.scope_id},
        "primary": {
            "name": request.objective,
            "value": primary if primary is None or count_metric else usd(primary),
            "unit": "count" if count_metric else "USD",
            "status": metric.primary_status,
        },
        "secondary": {
            "name": request.secondary_metric,
            "value": float(round(metric.secondary_rate_pct, 2))
            if metric.secondary_rate_pct is not None else None,
            "unit": "percent",
            "status": metric.secondary_status,
            "operator": request.secondary_operator,
            "limit": request.secondary_limit_pct,
            "meets_limit": metric.meets_limit,
        },
        "spend_usd": usd(metric.spend_cents),
    }
    if metric.outcomes is not None:
        row["qualifying_outcomes"] = metric.outcomes
    if metric.secondary_status == "confirmed":
        row["secondary"]["numerator"] = metric.sec_num
        row["secondary"]["denominator"] = metric.sec_den
    if bound := metric.secondary_bound:
        row["secondary"].update(
            best_case_pct=float(round(bound.best_case_pct, 2)),
            worst_case_pct=float(round(bound.worst_case_pct, 2)),
            max_additional_tolerable=bound.max_additional_tolerable,
        )
    return row


def comparison_finding(results: list[dict], isolated_change: bool) -> str:
    details = []
    for arm in results:
        primary = arm["primary"]
        secondary = arm["secondary"]
        primary_description = (
            f"{primary['name']} {primary['value']:g} {primary['unit']}"
            if primary["status"] == "confirmed" else f"{primary['name']} {primary['status']}"
        )
        secondary_description = (
            f"{secondary['name']} {secondary['value']:g}% ({secondary['numerator']}/"
            f"{secondary['denominator']}, {'passes' if secondary['meets_limit'] else 'fails'})"
            if secondary["status"] == "confirmed" else f"{secondary['name']} {secondary['status']}"
        )
        count = arm.get("qualifying_outcomes")
        outcome = f" and {count} qualifying outcomes" if count is not None else ""
        details.append(
            f"{arm['arm_id']} spent ${arm['spend_usd']:g}{outcome}. "
            f"{primary_description}. {secondary_description}."
        )
    conclusion = (
        "The recorded design isolates the stated change."
        if isolated_change else "The evidence supports a comparison of the complete arms."
    )
    return " ".join([*details, conclusion])


def output_row(request: Request, plan: Plan) -> tuple:
    allocations = [
        {"ad_variant_id": item.ad_id, "scope": {"scope_id": item.scope_id},
         "allocation_usd": usd(item.cents)}
        for item in plan.allocations
    ]
    metrics = [
        metric_row(request, item)
        for item in sorted(plan.metrics, key=lambda item: (item.scope_id, item.ad_id))
    ]
    return (
        request.case_id, compact_json(allocations), usd(plan.unallocated_cents),
        compact_json(metrics), compact_json(plan.creative_recs),
        compact_json(plan.comparisons), compact_json(plan.evidence_refs), plan.rationale,
    )


def write_csv(path: Path, rows: Iterable[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(HEADER)
        writer.writerows(rows)
