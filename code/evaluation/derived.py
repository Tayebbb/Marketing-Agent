"""Recompute common prose figures from the scoped plan and its cited terms."""

from collections import defaultdict
from fractions import Fraction
from itertools import combinations
import re


def number(value):
    return Fraction(str(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def derived_values(request, row, index):
    """Return currency and percentage sets; keep the units separate."""
    dollars, percentages = set(), set()
    metrics = row["decision_metrics_json"]
    allocations = {(item["scope"]["scope_id"], item["ad_variant_id"]): number(item["allocation_usd"])
                   for item in row["allocations_json"]}
    terms = defaultdict(list)
    for cited in row["evidence_refs_json"]:
        record = index.records.get(cited["source_id"], {})
        if record.get("scope_id") and record.get("ad_id") and record.get("max_spend_usd") is not None:
            terms[record["scope_id"], record["ad_id"]].append(record)
    for item in metrics:
        ad, scope = item["ad_variant_id"], item["scope"]["scope_id"]
        spend = number(item["spend_usd"])
        outcomes = item.get("qualifying_outcomes")
        if not spend or not outcomes:
            continue
        dollars.add(spend / outcomes)
        seats = [record for record in terms[scope, ad] if record.get("effective_on", "") <= request.as_of.isoformat()]
        active = max(seats, key=lambda record: (record["effective_on"], record["reported_on"], record["limit_id"]),
                     default={})
        bases = {number(active.get("max_spend_usd")), allocations.get((scope, ad))} - {None, Fraction(0)}
        for base in bases:
            projected = base * outcomes / spend
            unit = Fraction((request.outcome_value_cents or 0) - (request.incentive_cents or 0), 100)
            if request.objective == "net_value":
                signed = re.search(r"contribution is\s*\$\s*([\d.]+)\s+per", active.get("reason") or "", re.I)
                if signed:
                    unit = Fraction(signed[1]) - (Fraction(request.incentive_cents or 0, 100)
                                                   if "before the per-order incentive" in active["reason"] else 0)
                if unit:
                    dollars.update((unit, int(projected) * unit - base))
            dollars.add(Fraction(request.budget_cents, 100) - base)
    for key in ("ad_variant_id", "scope"):
        grouped = defaultdict(list)
        for item in metrics:
            group = item["scope"]["scope_id"] if key == "scope" else item["ad_variant_id"]
            grouped[group].append(item)
        for coalesced in grouped.values():
            if len(coalesced) < 2:
                continue
            if all(item.get("qualifying_outcomes") is not None for item in coalesced):
                outcomes = sum(item["qualifying_outcomes"] for item in coalesced)
                spend = sum(number(item["spend_usd"]) for item in coalesced)
                dollars.add(spend)
                if outcomes:
                    dollars.add(spend / outcomes)
            if all(item["secondary"].get("denominator") for item in coalesced):
                percentages.add(Fraction(100 * sum(item["secondary"]["numerator"] for item in coalesced),
                                         sum(item["secondary"]["denominator"] for item in coalesced)))
    for trial in row["comparisons_json"]:
        if trial.get("status") != "analyzed":
            continue
        arms = trial["results"]
        dollars.add(sum(number(item["spend_usd"]) for item in arms))
        for left, right in combinations(arms, 2):
            a, b = (number(item["primary"].get("value")) for item in (left, right))
            if a is not None and b is not None:
                if left["primary"]["unit"] == right["primary"]["unit"] == "USD":
                    dollars.add(abs(a - b))
                for base in (a, b):
                    if base > 0:
                        percentages.add(100 * abs(a - b) / base)
            a, b = (number(item["secondary"].get("value")) for item in (left, right))
            if a is not None and b is not None:
                percentages.add(abs(a - b))
    return dollars, percentages
