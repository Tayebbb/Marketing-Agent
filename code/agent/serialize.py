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
    return row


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
