"""Cutoff-safe comparison tools and deterministic proposal arithmetic."""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from sqlite3 import Row

from . import config
from .constraints import parse_limit_note, sentences, value_override
from .db import Database
from .evidence import EvidenceStore, aggregate_pair, group_rows, latest_visible
from .limits import select_effective_limit
from .metrics import compute_metrics
from .models import Request
from .serialize import comparison_finding, metric_row, usd
from .proposal_terms import TIMING_ASK, TestTerms, parse_test_terms


@dataclass(frozen=True)
class ComparisonGroup:
    comparison_id: str
    rows: tuple[Row, ...]
    scope_ids: frozenset[str]


def find_comparisons(
    campaign: str, ad_ids: set[str], scope_ids: set[str], as_of: date, *,
    store: EvidenceStore | None = None,
) -> list[ComparisonGroup]:
    store = store if store is not None else EvidenceStore(Database(config.DATASET))
    cutoff = as_of.isoformat()
    groups = []
    for comparison_id, rows in sorted(store.comparisons.items()):
        visible = [
            row for row in rows if row["reported_on"] <= cutoff
            and store.delivery_by_id[row["delivery_id"]]["delivery_date"] <= cutoff
        ]
        matched = False
        scopes = set()
        for row in visible:
            delivery = store.delivery_by_id[row["delivery_id"]]
            scope, ad = delivery["scope_id"], delivery["ad_id"]
            scopes.add(scope)
            matched |= store.ads[ad]["campaign_id"] == campaign and (ad in ad_ids or scope in scope_ids)
        if matched and len({row["arm_id"] for row in visible}) >= 2:
            groups.append(ComparisonGroup(comparison_id, tuple(visible), frozenset(scopes)))
    return groups


def describe_design(rows: tuple[Row, ...]) -> tuple[list[str], list[str], bool]:
    changes = {
        text.rstrip(".")
        for row in rows for text in sentences(row["changed_element"])
        if re.match(r"(?:the .* chang(?:ed|es)|added\b|removed\b|replaced\b|"
                    r"primary ad copy language from|the (?:caption adds|treatment adds|treatment moves))",
                    text, re.I)
    }
    if changes == {"The attachment changed from video to text only"}:
        changes = {"video attached versus text only"}
    if not changes:
        changes = {row["changed_element"] for row in rows if row["changed_element"]}
    controls = []
    for row in rows:
        declaration = re.match(
            r"(?:Both arms shared|Design controls and observed settings:)\s+([^.]+)", row["held_fixed"],
            re.I,
        )
        text = declaration[1] if declaration else row["held_fixed"]
        items = [re.sub(r"^and\s+", "", item.strip()) for item in text.strip(".").split(",")]
        aliases = {"CTA label": "CTA", "total arm spend": "spend", "platform and placement": "placement",
                   "audience eligibility": "audience"}
        controls.append([aliases.get(item, item) for item in items if item])
    fixed = [item for item in controls[0] if all(item in row for row in controls[1:])]
    change = next(iter(changes)).lower() if len(changes) == 1 else ""
    isolated = (
        bool(change) and {"audience", "placement", "offer"} <= set(fixed)
        and not re.search(r"\bboth\b|\band\b|\bplus\b|\bmixed\b|\bmultiple\b", change)
        and all(re.search(r"\brandom|mutually exclusive|disjoint subjects", row["assignment_method"], re.I)
                for row in rows)
    )
    return sorted(changes), fixed, isolated


def analyzed_comparison(
    request: Request, group: ComparisonGroup, store: EvidenceStore, directives: list,
) -> tuple[dict, dict[str, date | None]]:
    evidence = {group.comparison_id: max(date.fromisoformat(row["reported_on"]) for row in group.rows)}
    results = []
    for arm_id, rows in sorted(group_rows(list(group.rows), "arm_id").items()):
        deliveries = [store.delivery_by_id[key] for key in sorted({row["delivery_id"] for row in rows})]
        outcomes, secondary, terms = {}, {}, []
        for delivery in deliveries:
            delivery_id = delivery["delivery_id"]
            evidence[delivery_id] = date.fromisoformat(delivery["delivery_date"])
            evidence[delivery["ad_id"]] = None
            pair = delivery["scope_id"], delivery["ad_id"]
            _, choices = select_effective_limit(store.limits.get(pair, []), request.as_of)
            selected = next((row for row in choices if row["decision"] == "selected"), None)
            note_directives = parse_limit_note(selected) if selected else []
            term = value_override(pair, [*directives, *note_directives], request.as_of)
            if term is not None and term.source == "limit_note":
                evidence[term.source_id] = date.fromisoformat(max(selected["effective_on"], selected["reported_on"]))
            terms.append(term)
            for series, target, kind in (
                (store.outcomes.get((delivery_id, request.success_event), []), outcomes, "outcome"),
                (store.secondary.get((delivery_id, request.secondary_metric), []), secondary, "secondary"),
            ):
                if report := latest_visible(series, request.as_of, kind, []):
                    target[delivery_id] = report
                    evidence[report.report_id] = report.reported_on
        pooled = aggregate_pair("", "", deliveries, outcomes, secondary)
        equal_terms = all(item == terms[0] for item in terms)
        metric = compute_metrics(request, pooled, 0, value_override=terms[0] if equal_terms else None)
        arm = metric_row(request, metric)
        del arm["scope"], arm["ad_variant_id"]
        if request.objective == "net_value" and not equal_terms and pooled.outcome_status == "confirmed":
            margin_total = 0
            for delivery, term in zip(deliveries, terms):
                pick = outcomes.get(delivery["delivery_id"])
                if pick is None:
                    continue
                amount = term.params["value_cents"] if term else request.outcome_value_cents
                if amount is None:
                    margin_total = None
                    break
                incentive = (request.incentive_cents or 0) if term is None or term.params["before_incentive"] else 0
                margin_total += (amount - incentive) * pick.value
            arm["primary"].update(value=None if margin_total is None else usd(margin_total - pooled.spend_cents),
                                  status="unavailable" if margin_total is None else "confirmed")
        arm.update(arm_id=arm_id, delivery_ids=pooled.delivery_ids,
                   ad_variant_ids=sorted({delivery["ad_id"] for delivery in deliveries}),
                   source_ids=[*pooled.delivery_ids, *pooled.outcome_report_ids, *pooled.secondary_report_ids])
        results.append(arm)
    varied, fixed, isolated = describe_design(group.rows)
    return {
        "status": "analyzed", "comparison_id": group.comparison_id,
        "arms": [arm["arm_id"] for arm in results], "varied": varied, "held_fixed": fixed,
        "isolated_change": isolated, "results": results, "finding": comparison_finding(results, isolated),
    }, evidence


def proposal_arithmetic(request: Request, unallocated: int, terms: TestTerms) -> dict:
    fields = {}
    if terms.label:
        fields["slot"] = terms.label
    if terms.source_id:
        fields["quote_source_id"] = terms.source_id
    cost = terms.quoted_total_cents
    if cost is None and terms.media_cents is not None and terms.setup_cents is not None:
        cost = terms.arms * terms.media_cents + terms.setup_cents
    if cost is not None:
        fields.update(estimated_cost_usd=usd(cost), available_for_test_usd=usd(unallocated),
                      fits_budget=cost <= unallocated)
        if re.search(r"\bcould afford|affordable per arm\b", request.question, re.I):
            fields["per_arm_affordable_usd"] = usd(max(0, unallocated - (terms.setup_cents or 0)) // terms.arms)
        if re.search(r"\bshortfall\b", request.question, re.I):
            fields["shortfall_usd"] = usd(max(0, cost - unallocated))
        if re.search(r"\broom remains above\b", request.question, re.I):
            fields["headroom_usd"] = usd(max(0, unallocated - cost))
    if terms.required_per_arm is not None:
        fields["required_per_arm"] = terms.required_per_arm
    if terms.available_per_arm is not None:
        fields["available_per_arm"] = terms.available_per_arm
    if terms.required_per_arm is not None and terms.available_per_arm is not None:
        fields["fits_inventory"] = terms.required_per_arm <= terms.available_per_arm
    days = terms.delivery_days
    if days is None and terms.required_per_arm is not None and terms.per_day_per_arm:
        days = (terms.required_per_arm + terms.per_day_per_arm - 1) // terms.per_day_per_arm
    if terms.start is not None and days is not None and terms.review_days is not None:
        result = terms.start + timedelta(days=days + terms.review_days)
        fields.update(start_date=terms.start.isoformat(), delivery_days=days,
                      review_days=terms.review_days, result_date=result.isoformat())
        if terms.deadline is not None:
            fields.update(result_deadline=terms.deadline.isoformat(), fits_deadline=result <= terms.deadline)
    return fields


def build_proposal(
    request: Request, design: dict, unallocated: int, notes: list[tuple[str, str]],
) -> tuple[dict, list[str]]:
    terms = parse_test_terms(request, notes)
    options = [proposal_arithmetic(request, unallocated, quote) for quote in terms]
    chosen = max(options, key=lambda option: (
        all(option.get(check) is True for check in ("fits_budget", "fits_inventory", "fits_deadline")),
        option.get("required_per_arm", 0),
    ))
    output = {"status": "proposed", "comparison_id": None, **design, **chosen}
    flags = []
    if "estimated_cost_usd" not in chosen:
        flags.append("test_price_unavailable")
    timing_text = request.question.lower().replace("any stated review date", "")
    if "fits_deadline" not in chosen and (terms[0].deadline is not None or TIMING_ASK.search(timing_text)):
        flags.append("test_timing_unavailable")
    if len(options) > 1:
        output["slot_options"] = options
        if not all(chosen.get(check) is True for check in ("fits_budget", "fits_inventory", "fits_deadline")):
            flags.append("test_slots_infeasible")
    arm_count = terms[0].arms
    if arm_count != len(output["arms"]):
        output["arms"] = [
            design["arms"][index] if index < len(design["arms"]) else f"Treatment {index}"
            for index in range(arm_count)
        ]
    return output, flags
