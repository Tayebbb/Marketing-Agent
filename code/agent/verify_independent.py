"""Recompute the decision from read-only SQLite and compare it with the proposed plan."""

import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from functools import lru_cache
from itertools import product
from pathlib import Path

from .constraints import parse_limit_note, parse_question
from .config import CURRENT_MILESTONE
from .eligibility import Evidence, eligible, verify_artwork_reference
from .limits import select_effective_limit
from .models import ConstraintKind as Kind
from .models import Plan, Request, SecondaryBound, VerifyResult
from .serialize import comparison_finding, usd
from .proposal_terms import ANALYSIS, CREATIVE_ASK, PROPOSAL, ZERO_FOLLOWUP, deciding_pending, parse_test_terms

TABLES = ("case_scopes", "ads", "delivery_report", "outcome_reports", "secondary_reports", "ad_limits",
          "ab_tests", "video_segment_metrics")

# Correlated report picks use the delivery-and-event indexes and avoid multiplying spend
# when a delivery has several revisions.
DELIVERY_SQL = """
SELECT d.scope_id, d.ad_id, d.delivery_id, d.spend_usd,
       o.report_id AS outcome_id, o.count AS outcomes,
       r.report_id AS secondary_id, r.numerator, r.denominator
FROM delivery_report.delivery_report d
JOIN case_scopes.case_scopes s USING (scope_id)
JOIN ads.ads a USING (ad_id)
LEFT JOIN outcome_reports.outcome_reports o ON o.report_id = (
    SELECT report_id FROM outcome_reports.outcome_reports x
    WHERE x.delivery_id = d.delivery_id AND x.event = :event AND x.stage = 'outcome'
      AND x.reported_on <= :cutoff
    ORDER BY x.reported_on DESC,
             CAST(substr(x.report_id, instr(x.report_id, '_') + 1) AS INTEGER) DESC,
             x.report_id DESC
    LIMIT 1
)
LEFT JOIN secondary_reports.secondary_reports r ON r.report_id = (
    SELECT report_id FROM secondary_reports.secondary_reports x
    WHERE x.delivery_id = d.delivery_id AND x.metric = :metric AND x.reported_on <= :cutoff
    ORDER BY x.reported_on DESC,
             CAST(substr(x.report_id, instr(x.report_id, '_') + 1) AS INTEGER) DESC,
             x.report_id DESC
    LIMIT 1
)
WHERE s.case_id = :case AND s.eligible = 1 AND d.delivery_date <= :cutoff
  AND a.ad_source = 'campaign' AND a.campaign_id = :campaign
ORDER BY d.scope_id, d.ad_id, d.delivery_id
"""
ARM_SQL = DELIVERY_SQL.split("\nWHERE s.case_id", 1)[0] + """
JOIN ab_tests.ab_tests trial ON trial.delivery_id = d.delivery_id
WHERE trial.comparison_id = :comparison AND trial.arm_id = :arm
  AND trial.reported_on <= :cutoff AND d.delivery_date <= :cutoff
ORDER BY d.delivery_id
"""
APPROVED_NOTE = """
    AND lower(l.reason) NOT LIKE '%not approved for the current booking%'
    AND lower(l.reason) NOT LIKE 'next-cycle%'
    AND lower(l.reason) NOT LIKE 'next cycle%'
    AND lower(l.reason) NOT LIKE 'next release%'
    AND lower(l.reason) NOT LIKE 'next allocation window%'
    AND lower(l.reason) NOT LIKE 'next booking proposal%'
    AND lower(l.reason) NOT LIKE 'next roster refresh%'
    AND lower(l.reason) NOT LIKE 'the next flight%'
    AND lower(l.reason) NOT LIKE 'the next review%'
    AND lower(l.reason) NOT LIKE 'the next week%'
    AND lower(l.reason) NOT LIKE 'preliminary %superseded by the signed%'
    AND lower(l.reason) NOT LIKE '%the signed quote supersedes it%'
"""
INDEPENDENT_REQUIREMENT = re.compile(
    r"\b(?:must(?:\s+not)?|prohibit\w*|restrict\w*|"
    r"not approved|not cleared|never (?:previously )?(?:cleared|approved)|"
    r"not previously (?:cleared|approved)|sign[- ]?off|advis(?:e|ed) against|"
    r"display\s+only\b|keep\b.{0,80}\bunchanged\b|"
    r"only.{0,80}(?:approved|cleared)|(?:approval|clearance|sign[- ]?off).{0,60}"
    r"(?:\brequired\b|\bbegins\b)|\bbegins\b.{0,60}(?:approval|clearance|sign[- ]?off))\b",
    re.I,
)
ELIGIBILITY_CONTEXT = re.compile(
    r"\b(?:creative|artwork|ad|asset|footage|copy|placement|approval|clearance|sign[- ]?off|"
    r"legal|headline|visual|frame|image|video|cta)\b",
    re.I,
)
NO_RESTRICTION = re.compile(
    r"\b(?:no|without)\s+(?:restrictions?|(?:creative\s+)?approval)\b|"
    r"\bapproval\s+(?:is\s+)?not\s+required\b",
    re.I,
)


def cents(value: float | str) -> int:
    return int(Decimal(str(value)) * 100)


def independent_requirement_sentences(text: str) -> list[str]:
    result = []
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join((text or "").split())):
        if (not re.search(r"\brecommend\w*\b.*\b(?:test|experiment)\b", sentence, re.I)
                and not NO_RESTRICTION.search(sentence) and ELIGIBILITY_CONTEXT.search(sentence)
                and INDEPENDENT_REQUIREMENT.search(sentence)):
            result.append(sentence.strip())
    return result


def open_snapshot(directory: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        for table in TABLES:
            path = (directory / f"{table}.sqlite").resolve().as_uri()
            connection.execute(f"ATTACH DATABASE ? AS {table}", (f"{path}?mode=ro",))
    except BaseException:
        connection.close()
        raise
    return connection


def read_snapshot(connection: sqlite3.Connection, request: Request) -> tuple[dict, dict, dict]:
    filters = {
        "case": request.case_id, "event": request.success_event, "campaign": request.campaign_id,
        "metric": request.secondary_metric, "cutoff": request.as_of.isoformat(),
    }
    groups = defaultdict(list)
    for row in connection.execute(DELIVERY_SQL, filters):
        groups[row["scope_id"], row["ad_id"]].append(row)
    scopes = {
        row["scope_id"]: row["max_spend_usd"]
        for row in connection.execute(
            "SELECT scope_id, max_spend_usd FROM case_scopes WHERE case_id = :case AND eligible = 1",
            filters,
        )
    }
    limits = {}
    for row in connection.execute(
        f"""
        SELECT l.* FROM ad_limits.ad_limits l JOIN case_scopes.case_scopes s USING (scope_id)
        WHERE s.case_id = :case AND s.eligible = 1
          AND l.effective_on <= :cutoff AND l.reported_on <= :cutoff
          {APPROVED_NOTE}
        ORDER BY l.effective_on DESC, l.reported_on DESC, l.limit_id DESC
        """,
        filters,
    ):
        key = row["scope_id"], row["ad_id"]
        if key in groups:
            limits.setdefault(key, row)
    return groups, scopes, limits


def rebuild_evidence_coverage(connection, request, groups, limits, clearance, plan, observed_source_ids):
    """Rebuild report slots and exclusions from raw SQLite rather than trusting a case trace."""
    expected, confirmed, pending, unavailable = [], [], [], []

    def add(kind, source_id, status, *, delivery_id=None, scope_id=None, ad_id=None):
        record = {"kind": kind, "source_id": source_id, "status": status}
        if delivery_id:
            record["delivery_id"] = delivery_id
        if scope_id:
            record["scope_id"] = scope_id
        if ad_id:
            record["ad_id"] = ad_id
        expected.append(record)
        if status == "confirmed" and source_id:
            confirmed.append(source_id)
        elif status == "pending" and source_id:
            pending.append(source_id)
        elif status == "unavailable":
            unavailable.append(record)

    for (scope_id, ad_id), deliveries in sorted(groups.items()):
        limit = limits.get((scope_id, ad_id))
        if limit:
            add("ad_limit", limit["limit_id"], "retrieved", scope_id=scope_id, ad_id=ad_id)
        for row in deliveries:
            add("delivery", row["delivery_id"], "retrieved", delivery_id=row["delivery_id"],
                scope_id=scope_id, ad_id=ad_id)
            outcome_status = ("unavailable" if row["outcome_id"] is None else
                              "pending" if row["outcomes"] is None else "confirmed")
            add("primary_outcome", row["outcome_id"], outcome_status,
                delivery_id=row["delivery_id"], scope_id=scope_id, ad_id=ad_id)
            secondary_status = (
                "unavailable" if row["secondary_id"] is None or not row["denominator"] else
                "pending" if row["numerator"] is None else "confirmed"
            )
            add("secondary_metric", row["secondary_id"], secondary_status,
                delivery_id=row["delivery_id"], scope_id=scope_id, ad_id=ad_id)

    excluded = []
    for row in connection.execute(
        """
        SELECT d.delivery_id, d.scope_id, d.ad_id, d.delivery_date, s.eligible,
               a.ad_source, a.campaign_id
        FROM delivery_report.delivery_report d
        JOIN case_scopes.case_scopes s USING (scope_id)
        LEFT JOIN ads.ads a USING (ad_id)
        WHERE s.case_id = ?
        ORDER BY d.delivery_id
        """,
        (request.case_id,),
    ):
        if row["delivery_date"] > request.as_of.isoformat():
            reason = "after_cutoff"
        elif not row["eligible"]:
            reason = "ineligible_scope"
        elif row["ad_source"] != "campaign":
            reason = "not_campaign_ad"
        elif row["campaign_id"] != request.campaign_id:
            reason = "different_campaign"
        else:
            continue
        excluded.append({"delivery_id": row["delivery_id"], "scope_id": row["scope_id"],
                         "ad_id": row["ad_id"], "reason": reason})

    missing_mandatory = [
        {"scope_id": scope, "ad_id": ad, "requirement": finding.requirement,
         "source_ids": sorted({item.source_id for item in finding.evidence})}
        for (scope, ad), finding in sorted(clearance.items())
        if finding.mandatory and finding.state == "REVIEW_REQUIRED"
    ]
    expected_ids = {item["source_id"] for item in expected if item["source_id"]}
    retrieved_ids = observed_source_ids if observed_source_ids is not None else {
        item.get("source_id") for item in plan.evidence_refs if isinstance(item, dict)
    }
    return {
        "expected": expected,
        "retrieved": sorted(expected_ids & set(retrieved_ids)),
        "confirmed": sorted(set(confirmed)),
        "pending": sorted(set(pending)),
        "unavailable": unavailable,
        "excluded": excluded,
        "missing_mandatory": missing_mandatory,
    }


def recompute_metric(
    request: Request, deliveries: list[sqlite3.Row], pair_cap: int,
    margin_cents: int | None, minimum_outcomes: int = 0, secondary_floor: Fraction | None = None,
    bounded: SecondaryBound | None = None,
) -> dict:
    spend = sum(cents(row["spend_usd"]) for row in deliveries)
    observed_outcomes = [row for row in deliveries if row["outcome_id"] is not None]
    if any(row["outcomes"] is None for row in observed_outcomes):
        outcome_status = "pending"
    elif not observed_outcomes or len(observed_outcomes) < len(deliveries):
        outcome_status = "unavailable"
    else:
        outcome_status = "confirmed"
    count = sum(row["outcomes"] for row in observed_outcomes) if outcome_status == "confirmed" else None
    settled = outcome_status == "confirmed"

    secondary = [row for row in deliveries if row["secondary_id"] is not None]
    if any(row["numerator"] is None and row["denominator"] for row in secondary):
        sec_status = "pending"
    elif (not secondary or len(secondary) < len(deliveries)
          or any(not row["denominator"] for row in secondary)):
        sec_status = "unavailable"
    else:
        sec_status = "confirmed"
    numerator = denominator = rate = meets = None
    if sec_status == "confirmed":
        numerator = sum(row["numerator"] for row in secondary)
        denominator = sum(row["denominator"] for row in secondary)
        rate = Fraction(100 * numerator, denominator)
        ceiling = Fraction(str(request.secondary_limit_pct))
        meets = rate <= ceiling if request.secondary_operator == "<=" else rate >= ceiling
        if secondary_floor is not None:
            meets = meets and rate >= secondary_floor
    if bounded is not None:
        meets = bounded.meets_limit

    primary_value = score = None
    primary_status = outcome_status
    if request.objective == "net_value":
        if margin_cents is None:
            primary_status = "unavailable"
        elif settled:
            primary_value = margin_cents * count - spend
            if count and spend:
                score = Fraction(primary_value, spend)
    elif settled and request.objective == "max_confirmed_outcomes":
        primary_value = count
    elif settled and count:
        primary_value = Fraction(spend, count)
    elif settled:
        primary_status = "unavailable"
    if request.objective != "net_value" and settled and count and spend:
        score = Fraction(count, spend)

    fundable = bool(
        primary_status == "confirmed" and (sec_status == "confirmed" or bounded is not None)
        and meets and count and count >= minimum_outcomes
        and pair_cap > 0 and score is not None and score > 0
    )
    return {
        "delivery_ids": [row["delivery_id"] for row in deliveries], "spend_cents": spend,
        "outcomes": count, "outcome_status": outcome_status,
        "outcome_report_ids": [row["outcome_id"] for row in deliveries if row["outcome_id"]],
        "secondary_report_ids": [row["secondary_id"] for row in deliveries if row["secondary_id"]],
        "sec_num": numerator, "sec_den": denominator, "sec_status": sec_status,
        "secondary_status": sec_status, "secondary_rate_pct": rate, "meets_limit": meets,
        "primary_value": primary_value, "primary_status": primary_status,
        "score": score, "cap_cents": pair_cap, "fundable": fundable,
        "secondary_bound": bounded,
    }


def verify_independent(
    request: Request, plan: Plan, directory: Path, *, policy: str = "uncapped",
    milestone: int = CURRENT_MILESTONE, observed_source_ids: set[str] | None = None,
    artwork: list[dict] | None = None,
) -> VerifyResult:
    errors = []
    warnings = []
    coverage = {}
    if observed_source_ids is not None:
        for ref in plan.evidence_refs:
            if isinstance(ref, dict) and isinstance(ref.get("source_id"), str):
                if ref["source_id"] not in observed_source_ids:
                    errors.append(f"Citation absent from case tool evidence: {ref['source_id']}")
    directives = defaultdict(list)
    for item in parse_question(request):
        directives[item.kind].append(item.params)
    with closing(open_snapshot(directory)) as connection:
        groups, scopes, limits = read_snapshot(connection, request)
        clearance, catalog, windows = independent_clearance(connection, request, groups, artwork) if artwork is not None else ({}, {}, {})
        coverage = rebuild_evidence_coverage(
            connection, request, groups, limits, clearance, plan, observed_source_ids,
        )
        check_citations(connection, request, plan, limits, errors)
        if artwork is not None:
            for allocation in plan.allocations:
                pair = allocation.scope_id, allocation.ad_id
                finding = clearance.get(pair)
                if finding and not finding.permits_spend:
                    errors.append(f"Creative clearance prohibits allocation {pair}: {finding.status}")
                if finding and finding.permits_spend and finding.condition and finding.condition not in plan.rationale:
                    errors.append(f"Required creative condition omitted for {pair}")
            for finding in clearance.values():
                if finding.mandatory and any(source.reference() not in plan.evidence_refs for source in finding.evidence):
                    errors.append(f"Missing typed creative evidence for {finding.requirement}")
        if milestone >= 3:
            check_m3_outputs(connection, request, plan, groups, scopes, limits, directives, policy, errors,
                             retrieved_source_ids=observed_source_ids, artwork=artwork,
                             catalog=catalog, windows=windows)
        extra_clearances = {
            pair: check_extra_audits(
                connection, request, plan, records, directives[Kind.ADDITIONAL_SECONDARY_LIMIT], errors,
            )
            for pair, records in groups.items()
        }
        region_by_scope = dict(connection.execute(
            "SELECT scope_id, region FROM case_scopes WHERE case_id = ?", (request.case_id,),
        ).fetchall())
    cited_ids = {item.get("source_id") for item in plan.evidence_refs if isinstance(item, dict)}
    expected_refs = {request.case_id}
    for (scope_id, _), records in groups.items():
        expected_refs.add(scope_id)
        for row in records:
            expected_refs.update(row[key] for key in ("delivery_id", "outcome_id", "secondary_id")
                                 if row[key] is not None)
    if missing := expected_refs - cited_ids:
        errors.append(f"Missing independent evidence citations: {sorted(missing)}")
    min_confirmed = max((item["count"] for item in directives[Kind.MIN_CONFIRMED_OUTCOMES]), default=0)
    secondary_floor = max(
        (Fraction(item["limit_pct"]) for item in directives[Kind.SECONDARY_FLOOR]), default=None,
    )
    bounded = recompute_secondary_bounds(request, groups, directives[Kind.SECONDARY_BOUND], secondary_floor, errors)
    projection = directives[Kind.PROJECTION_FLOOR]
    min_projected = max((item.get("minimum", 0) for item in projection), default=0)
    full_alternatives = directives[Kind.FULL_BUDGET_ALTERNATIVES]
    blocks_only = bool(full_alternatives or directives[Kind.INDIVISIBLE_BLOCK])
    max_count = min(
        [item["count"] for item in directives[Kind.AT_MOST_N_ALLOCATIONS]]
        + ([1] if full_alternatives else [len(groups)]),
    )
    held = max((item["amount_cents"] for item in directives[Kind.RESERVE]), default=0)
    budget = max(0, request.budget_cents - held)
    shared = sorted(
        (item for item in directives[Kind.SHARED_SPEND_CAP]
         if item["effective_on"] <= request.as_of.isoformat()),
        key=lambda item: (item["effective_on"], -item["amount_cents"]),
    )
    group_limit = shared[-1]["amount_cents"] if shared else None
    group_ads = frozenset(shared[-1]["ad_ids"]) if shared else frozenset()
    group_spend = sum(item.cents for item in plan.allocations
                      if item.ad_id in group_ads and type(item.cents) is int)
    if group_limit is not None and group_spend > group_limit:
        errors.append(f"Shared spend cap exceeded for {sorted(group_ads)}: {group_spend} > {group_limit}")
    expected, fixed, margins = {}, {}, {}
    scope_rooms = {
        key: (request.budget_cents if policy == "uncapped" else 0) if value is None else cents(value)
        for key, value in scopes.items()
    }
    for pair, deliveries in groups.items():
        scope_cap = scopes[pair[0]]
        limit = limits.get(pair)
        ad_cap = limit["max_spend_usd"] if limit else None
        present_caps = [cents(value) for value in (scope_cap, ad_cap) if value is not None]
        cap = min(present_caps, default=request.budget_cents)
        if (limit and limit["remaining_capacity"] == 0) or (scope_cap is None and policy == "exclude"):
            cap = 0
        note_terms = {item.kind: item.params for item in parse_limit_note(limit)} if limit else {}
        if Kind.INDIVISIBLE_BLOCK in note_terms:
            fixed[pair] = note_terms[Kind.INDIVISIBLE_BLOCK]["amount_cents"]
        elif full_alternatives:
            fixed[pair] = min(item.get("amount_cents", request.budget_cents) for item in full_alternatives)
        question_values = [
            item for item in directives[Kind.PER_AD_VALUE_OVERRIDE] if item["ad_id"] == pair[1]
            and item["effective_on"] <= request.as_of.isoformat()
        ]
        selected = note_terms.get(Kind.PER_AD_VALUE_OVERRIDE)
        if selected is None and question_values:
            selected = sorted(question_values, key=lambda item: item["effective_on"])[-1]
        incentive = request.incentive_cents or 0
        if selected is None:
            margin = None if request.outcome_value_cents is None else request.outcome_value_cents - incentive
        else:
            margin = selected["value_cents"] - (incentive if selected["before_incentive"] else 0)
        margins[pair] = margin
        expected[pair] = recompute_metric(
            request, deliveries, cap, margin, min_confirmed, secondary_floor, bounded.get(pair),
        )
        expected[pair]["fundable"] = expected[pair]["fundable"] and extra_clearances[pair]
        if pair in clearance and not clearance[pair].permits_spend:
            expected[pair]["fundable"] = False

    observed = {(metric.scope_id, metric.ad_id): metric for metric in plan.metrics}
    if expected.keys() != observed.keys() or len(observed) != len(plan.metrics):
        errors.append("Independent snapshot and plan have different metric pairs")
    for pair in expected.keys() & observed.keys():
        for name, value in expected[pair].items():
            actual = getattr(observed[pair], name)
            if actual != value:
                errors.append(f"{pair} {name}: computed {value!r}, plan has {actual!r}")
    actual_total = check_allocations(
        request, plan, expected, fixed, scope_rooms, budget, max_count, blocks_only,
        bool(projection), min_confirmed, min_projected, margins, errors,
    )
    usable = [
        key for key, metric in expected.items() if metric["fundable"] and (not blocks_only or key in fixed)
    ]
    portfolios = directives[Kind.FIXED_PORTFOLIO]
    if portfolios:
        check_portfolio(request, plan, portfolios[0], expected, region_by_scope, scope_rooms, errors)
    elif not errors and len(usable) <= 12:
        optimum = exact_objective(
            request, expected, scope_rooms, fixed, margins, usable, budget,
            max_count, bool(projection), min_projected, group_ads, group_limit,
        )
        if actual_total < optimum:
            errors.append(f"Suboptimal plan: objective {actual_total}, independent optimum {optimum}")
    elif len(usable) > 12:
        warnings.append(f"Exact optimality check skipped for {len(usable)} fundable pairs")
    if not isinstance(plan.comparisons, list) or not isinstance(plan.creative_recs, list):
        errors.append("Comparison and creative fields must be arrays")
    elif milestone <= 2 and (plan.comparisons or plan.creative_recs):
        errors.append("Comparisons and creative recommendations must be empty through M2")
    return VerifyResult(not errors, errors, warnings, coverage)


SOURCE_TABLES = {
    "delivery": ("delivery_report", "delivery_id", "delivery_date"),
    "outcome-report": ("outcome_reports", "report_id", "reported_on"),
    "secondary-report": ("secondary_reports", "report_id", "reported_on"),
    "ad-limit": ("ad_limits", "limit_id", "max(reported_on, effective_on)"),
    "scope": ("case_scopes", "scope_id", "NULL"),
    "ad": ("ads", "ad_id", "NULL"),
    "ab-test": ("ab_tests", "comparison_id", "min(reported_on)"),
    "video-segment": ("video_segment_metrics", "segment_report_id", "reported_on"),
}


def independent_clearance(connection, request, groups, artwork):
    results, catalog, windows = {}, {}, defaultdict(list)
    cutoff = request.as_of.isoformat()
    resolutions = None
    for (scope, ad), deliveries in groups.items():
        catalog[ad] = dict(connection.execute("SELECT * FROM ads WHERE ad_id = ?", (ad,)).fetchone())
        notes = connection.execute(
            "SELECT * FROM ad_limits WHERE scope_id = ? AND ad_id = ? AND reported_on <= ? AND effective_on <= ?",
            (scope, ad, cutoff, cutoff),
        ).fetchall()
        pair_windows = [tuple(row) for delivery in deliveries for row in connection.execute(
            "SELECT segment_start_ms, segment_end_ms FROM video_segment_metrics WHERE delivery_id = ? AND reported_on <= ?",
            (delivery["delivery_id"], cutoff),
        )]
        windows[ad].extend(pair_windows)
        base = eligible(request, {"scope_id": scope, "eligible": True}, catalog[ad], notes, artwork, pair_windows)
        _, choices = select_effective_limit(notes, request.as_of)
        selected = next((row for row in choices if row["decision"] == "selected"), None)
        sources = [(request.case_id, request.question)]
        if selected:
            sources.append((selected["limit_id"], selected["reason"]))
        signals = []
        for source_id, text in sources:
            signals.extend(Evidence("restriction_signal", source_id, sentence)
                           for sentence in independent_requirement_sentences(text))

        if base.status == "blocked":
            result = replace(base, decision_state="BLOCKED", reasons=("Binding requirement failed",))
        else:
            state = "CLEARED" if base.status == "cleared" else "REVIEW_REQUIRED"
            requirement = base.requirement
            unmatched_signals = signals if state == "CLEARED" and not base.mandatory else []
            if unmatched_signals:
                state = "REVIEW_REQUIRED"
                requirement = "Independent raw-source requirement scan"
            evidence = (*base.evidence, *unmatched_signals)
            review_id = None
            reasons = []
            if state == "REVIEW_REQUIRED":
                pending = ([base.requirement] if base.status != "cleared"
                           else [item.detail for item in unmatched_signals])
                rid_input = [request.case_id, scope, ad, base.requirement + "|" + "|".join(pending),
                             "|".join(item.detail for item in base.evidence)]
                review_id = "rev_" + hashlib.sha256(
                    json.dumps(rid_input, ensure_ascii=True).encode(),
                ).hexdigest()[:16]
                reasons.append("Independent verifier found unresolved requirement evidence")
                if resolutions is None:
                    from .review import load_resolutions
                    resolutions = load_resolutions()
                resolution = resolutions.get(review_id)
                if resolution and resolution.get("status") == "approved":
                    state = "CLEARED"
                    reasons.append(f"Human clearance by {resolution['reviewer']}")
                elif resolution and resolution.get("status") == "rejected":
                    state = "BLOCKED"
                    reasons.append(f"Human rejection by {resolution['reviewer']}")
            result = replace(
                base, status={"CLEARED": "cleared", "BLOCKED": "blocked"}.get(state, "unknown"),
                mandatory=base.mandatory or bool(unmatched_signals), requirement=requirement, evidence=evidence,
                decision_state=state, review_id=review_id, reasons=tuple(reasons),
            )
        results[scope, ad] = result
    return results, catalog, windows


def check_m3_outputs(connection, request, plan, groups, scopes, limits, directives, policy, errors,
                     *, retrieved_source_ids=None, artwork=None, catalog=None, windows=None):
    cited = {ref.get("source_id") for ref in plan.evidence_refs if isinstance(ref, dict)}
    if not isinstance(plan.comparisons, list) or not isinstance(plan.creative_recs, list):
        return
    notes = sorted({(row["limit_id"], row["reason"]) for row in limits.values()})
    rooms = {scope: (request.budget_cents if policy == "uncapped" else 0) if cap is None else cents(cap)
             for scope, cap in scopes.items()}
    pending = deciding_pending(plan, rooms)
    conditional = ZERO_FOLLOWUP.search(request.question)
    qualifying_zero = conditional is None or any(
        key[1] == conditional[1] and
        (observed := [row["outcomes"] for row in deliveries if row["outcome_id"] is not None]) and
        all(count == 0 for count in observed)
        for key, deliveries in groups.items()
    )
    requested_artwork = artwork is not None and re.search(r"artwork|creative|footage|opening|first.flavor", request.question, re.I)
    if plan.creative_recs and (not (CREATIVE_ASK.search(request.question) or requested_artwork) or not qualifying_zero):
        errors.append("Creative output lacks a request trigger")
    seen = set()
    for comparison in plan.comparisons:
        if not isinstance(comparison, dict):
            errors.append("Invalid comparison item")
            continue
        for field in ("arms", "varied", "held_fixed"):
            value = comparison.get(field)
            if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
                errors.append(f"Invalid comparison {field}")
        comparison_id = comparison.get("comparison_id")
        if comparison.get("status") == "analyzed" and isinstance(comparison_id, str):
            if not (ANALYSIS.search(request.question) or pending or
                    (retrieved_source_ids is not None and comparison_id in retrieved_source_ids)):
                errors.append(f"Analysis {comparison_id} lacks a comparison trigger")
            if comparison_id in seen:
                errors.append(f"Duplicate analysis {comparison_id}")
            seen.add(comparison_id)
            check_analyzed(connection, request, comparison, groups, directives, cited, errors)
        elif comparison.get("status") == "proposed" and comparison_id is None:
            if not (pending or PROPOSAL.search(request.question) and qualifying_zero):
                errors.append("Proposed test lacks a request or decision-driving pending report trigger")
            if None in seen:
                errors.append("Duplicate proposed test")
            seen.add(None)
            check_proposal(request, plan.unallocated_cents, comparison, notes, cited, errors)
            if artwork is not None and re.search(r"isolated first.flavo[u]?r shot", request.question, re.I):
                arms_text = " ".join(comparison.get("arms", ()))
                if comparison.get("varied") != ["First-flavor shot"] or not (
                    re.search(r"opening|shot|frame", arms_text, re.I)
                    and re.search(r"flavou?r|wrapper", arms_text, re.I)
                ):
                    errors.append("Proposed test must isolate the requested first-flavor shot")
        else:
            errors.append("Invalid comparison status or ID")
    for recommendation in plan.creative_recs:
        if artwork is not None and recommendation.get("element", "").startswith("Served artwork"):
            ad = recommendation.get("ad_variant_id")
            if ad not in catalog or not verify_artwork_reference(
                    recommendation, plan.evidence_refs, catalog[ad], artwork, windows.get(ad, [])):
                errors.append(f"Served artwork reference is unverified for {ad}")
        else:
            check_creative(connection, request, recommendation, cited, errors)


def check_creative(connection, request, item, cited, errors):
    if not isinstance(item, dict) or not isinstance(item.get("source_id"), str):
        errors.append("Creative recommendation has no source")
        return
    source = item["source_id"]
    ad = item.get("ad_variant_id")
    if source not in cited or ad not in cited:
        errors.append(f"Uncited creative source {source} or ad {ad}")
    reference = item.get("reference")
    if not isinstance(reference, str) or not reference:
        errors.append(f"Missing creative reference for {source}")
        return
    if source.startswith("video-segment_"):
        row = connection.execute(
            """
            SELECT v.segment_start_ms, v.segment_end_ms
            FROM video_segment_metrics v JOIN delivery_report d USING (delivery_id)
            WHERE v.segment_report_id = ? AND v.reported_on <= ?
              AND d.delivery_date <= ? AND d.ad_id = ?
            """, (source, request.as_of.isoformat(), request.as_of.isoformat(), ad),
        ).fetchone()

        def stamp(ms):
            mins, remainder = divmod(ms, 60000)
            sec, millis = divmod(remainder, 1000)
            return f"{mins:02}:{sec:02}" + (f".{millis:03}" if millis else "")

        if row is None or reference != "–".join(stamp(ms) for ms in row):
            errors.append(f"Invalid cutoff segment or timestamp in {source}")
    else:
        row = connection.execute(
            "SELECT ad_copy FROM ads WHERE ad_id = ? AND campaign_id = ?",
            (source, request.campaign_id),
        ).fetchone()
        if source != ad or row is None or not row[0] or reference not in row[0]:
            errors.append(f"Creative copy is absent from {source}")


def check_proposal(request, unallocated, proposal, notes, cited, errors):
    terms = parse_test_terms(request, notes)
    if isinstance(proposal.get("arms"), list) and len(proposal["arms"]) != terms[0].arms:
        errors.append("Proposed test has the wrong number of arms")
    expected = [recalculate_proposal(request, unallocated, quote) for quote in terms]
    best = max(expected, key=lambda option: (
        option.get("fits_budget") is True and option.get("fits_inventory") is True
        and option.get("fits_deadline") is True, option.get("required_per_arm", 0),
    ))
    if len(expected) > 1:
        best = {**best, "slot_options": expected}
    structured = {
        "slot", "slot_options", "quote_source_id", "estimated_cost_usd", "available_for_test_usd",
        "fits_budget", "fits_deadline", "result_deadline", "result_date", "start_date", "delivery_days",
        "review_days", "fits_inventory", "required_per_arm", "available_per_arm",
        "shortfall_usd", "per_arm_affordable_usd", "headroom_usd",
    }
    for name in structured:
        if (name in best) != (name in proposal) or (name in best and proposal[name] != best[name]):
            errors.append(f"Proposed test {name}: expected {best.get(name)!r}, received {proposal.get(name)!r}")
    for quote in terms:
        if quote.source_id and quote.source_id not in cited:
            errors.append(f"Uncited proposal quote {quote.source_id}")
    decision = proposal.get("decision_rule")
    if not isinstance(decision, str) or f"{request.secondary_limit_pct:g}%" not in decision:
        errors.append("Proposed test decision rule omits the secondary threshold")


def recalculate_proposal(request, unallocated, quote):
    output = {}
    if quote.source_id:
        output["quote_source_id"] = quote.source_id
    if quote.label:
        output["slot"] = quote.label
    total = quote.quoted_total_cents
    if total is None and quote.media_cents is not None and quote.setup_cents is not None:
        total = sum([quote.media_cents] * quote.arms, start=quote.setup_cents)
    if total is not None:
        output.update(estimated_cost_usd=usd(total), available_for_test_usd=usd(unallocated),
                      fits_budget=unallocated >= total)
        question = request.question.lower()
        if "could afford" in question or "affordable per arm" in question:
            after_fee = max(unallocated - (quote.setup_cents or 0), 0)
            output["per_arm_affordable_usd"] = usd(divmod(after_fee, quote.arms)[0])
        if "shortfall" in question:
            output["shortfall_usd"] = usd(max(total - unallocated, 0))
        if "room remains above" in question:
            output["headroom_usd"] = usd(max(unallocated - total, 0))
    if quote.required_per_arm is not None:
        output["required_per_arm"] = quote.required_per_arm
    if quote.available_per_arm is not None:
        output["available_per_arm"] = quote.available_per_arm
    if quote.required_per_arm is not None and quote.available_per_arm is not None:
        output["fits_inventory"] = quote.available_per_arm >= quote.required_per_arm
    delivery = quote.delivery_days
    if delivery is None and quote.per_day_per_arm and quote.required_per_arm is not None:
        full, extra = divmod(quote.required_per_arm, quote.per_day_per_arm)
        delivery = full + bool(extra)
    if quote.start is not None and delivery is not None and quote.review_days is not None:
        result = quote.start + timedelta(days=delivery) + timedelta(days=quote.review_days)
        output.update(start_date=str(quote.start), result_date=str(result), delivery_days=delivery,
                      review_days=quote.review_days)
        if quote.deadline is not None:
            output.update(result_deadline=str(quote.deadline), fits_deadline=not result > quote.deadline)
    return output


def check_analyzed(connection, request, comparison, groups, directives, cited, errors):
    identifier = comparison["comparison_id"]
    cutoff = request.as_of.isoformat()
    rows = connection.execute(
        """
        SELECT t.arm_id, d.scope_id FROM ab_tests t JOIN delivery_report d USING (delivery_id)
        WHERE t.comparison_id = ? AND t.reported_on <= ? AND d.delivery_date <= ?
        ORDER BY t.arm_id, t.delivery_id
        """, (identifier, cutoff, cutoff),
    ).fetchall()
    visible_arms = sorted({row["arm_id"] for row in rows})
    existing_scopes = {scope for scope, _ in groups}
    if (identifier not in cited or len(visible_arms) < 2
            or not any(row["scope_id"] in existing_scopes for row in rows)):
        errors.append(f"Uncited or irrelevant analyzed comparison {identifier}")
        return
    if comparison.get("arms") != visible_arms:
        errors.append(f"Analyzed comparison {identifier} has incorrect arm IDs")
    expected = []
    for arm in visible_arms:
        deliveries = connection.execute(ARM_SQL, {
            "cutoff": cutoff, "event": request.success_event, "metric": request.secondary_metric,
            "comparison": identifier, "arm": arm,
        }).fetchall()
        facts = recompute_metric(request, deliveries, 0, None)
        if request.objective == "net_value" and facts["outcome_status"] == "confirmed":
            total, available = net_arm_contribution(connection, request, deliveries, directives, cited, errors)
            facts["primary_value"] = total - facts["spend_cents"] if available else None
            facts["primary_status"] = "confirmed" if available else "unavailable"
        primary = facts["primary_value"]
        counts = [facts["sec_num"], facts["sec_den"]]
        rate = facts["secondary_rate_pct"]
        sources = facts["delivery_ids"] + facts["outcome_report_ids"] + facts["secondary_report_ids"]
        ad_ids = sorted({delivery["ad_id"] for delivery in deliveries})
        for source in set(sources + ad_ids) - cited:
            errors.append(f"Uncited evidence {source} for {identifier}")
        record = {
            "arm_id": arm, "delivery_ids": facts["delivery_ids"], "ad_variant_ids": ad_ids,
            "source_ids": sources, "spend_usd": usd(facts["spend_cents"]),
            "primary": {
                "name": request.objective, "status": facts["primary_status"],
                "unit": "count" if request.objective == "max_confirmed_outcomes" else "USD",
                "value": primary if primary is None or request.objective == "max_confirmed_outcomes" else usd(primary),
            },
            "secondary": {
                "name": request.secondary_metric, "status": facts["sec_status"], "unit": "percent",
                "operator": request.secondary_operator, "limit": request.secondary_limit_pct,
                "meets_limit": facts["meets_limit"], "value": None if rate is None else float(round(rate, 2)),
            },
        }
        if facts["sec_status"] == "confirmed":
            record["secondary"].update(numerator=counts[0], denominator=counts[1])
        if facts["outcomes"] is not None:
            record["qualifying_outcomes"] = facts["outcomes"]
        expected.append(record)
    isolated = comparison.get("isolated_change")
    if type(isolated) is not bool or (isolated and (
        len(comparison.get("varied", [])) != 1
        or not {"offer", "placement", "audience"} <= set(comparison.get("held_fixed", []))
    )):
        errors.append(f"Unsupported single-change claim in {identifier}")
    if comparison.get("results") != expected:
        errors.append(f"Analyzed arm results for {identifier} differ from raw pooled reports")
    if comparison.get("finding") != comparison_finding(expected, bool(isolated)):
        errors.append(f"Analyzed finding for {identifier} differs from recomputed results")


def net_arm_contribution(connection, request, deliveries, directives, cited, errors):
    total = 0
    for row in deliveries:
        if row["outcome_id"] is None:
            continue
        limit = connection.execute(
            f"""
            SELECT l.* FROM ad_limits l WHERE l.scope_id = ? AND l.ad_id = ?
              AND l.effective_on <= ? AND l.reported_on <= ? {APPROVED_NOTE}
            ORDER BY l.effective_on DESC, l.reported_on DESC, l.limit_id DESC LIMIT 1
            """,
            (row["scope_id"], row["ad_id"], *([request.as_of.isoformat()] * 2)),
        ).fetchone()
        note = next((item for item in (parse_limit_note(limit) if limit else [])
                     if item.kind == Kind.PER_AD_VALUE_OVERRIDE), None)
        if note and note.source_id not in cited:
            errors.append(f"Uncited analyzed finance evidence {note.source_id}")
        question_values = sorted(
            (item for item in directives[Kind.PER_AD_VALUE_OVERRIDE] if item["ad_id"] == row["ad_id"]
             and item["effective_on"] <= request.as_of.isoformat()),
            key=lambda item: item["effective_on"],
        )
        selected = note.params if note else question_values[-1] if question_values else None
        unit = selected["value_cents"] if selected else request.outcome_value_cents
        if unit is None:
            return 0, False
        if selected is None or selected["before_incentive"]:
            unit -= request.incentive_cents or 0
        total += unit * row["outcomes"]
    return total, True



def check_citations(connection, request, plan, effective_limits, errors) -> None:
    cutoff = request.as_of.isoformat()
    cited = set()
    for ref in plan.evidence_refs:
        if not isinstance(ref, dict) or not isinstance(ref.get("source_id"), str):
            errors.append("Invalid evidence citation")
            continue
        source_id = ref["source_id"]
        cited.add(source_id)
        if source_id == request.case_id:
            continue
        detail = ref.get("detail", "")
        if isinstance(detail, str) and (
            detail.startswith("[signed_clearance]") and not source_id.startswith("ad-limit_")
            or detail.startswith(("[served_artwork]", "[catalog_copy]")) and not source_id.startswith("ad_")
        ):
            errors.append(f"Typed evidence kind does not match citation {source_id}")
        source = SOURCE_TABLES.get(source_id.split("_", 1)[0])
        if source is None:
            errors.append(f"Unknown citation {source_id}")
            continue
        table, identity, visible_on = source
        row = connection.execute(
            f"SELECT {visible_on} FROM {table}.{table} WHERE {identity} = ?", (source_id,),
        ).fetchone()
        if row is None or (table == "ab_tests" and row[0] is None):
            errors.append(f"Unknown citation {source_id}")
        elif row[0] is not None and row[0] > cutoff:
            errors.append(f"Citation {source_id} was unavailable at the cutoff")
    missing_limits = {item["limit_id"] for item in effective_limits.values()} - cited
    if missing_limits:
        errors.append(f"Missing effective limit citations: {sorted(missing_limits)}")


def check_extra_audits(connection, request, plan, records, audits, errors) -> bool:
    cited = {item.get("source_id") for item in plan.evidence_refs if isinstance(item, dict)}
    for audit in audits:
        observed = []
        for delivery in records:
            row = connection.execute(
                """
                SELECT report_id, numerator, denominator FROM secondary_reports
                WHERE delivery_id = ? AND metric = ? AND reported_on <= ?
                ORDER BY reported_on DESC, CAST(substr(report_id, instr(report_id, '_') + 1) AS INT) DESC,
                         report_id DESC LIMIT 1
                """,
                (delivery["delivery_id"], audit["metric"], request.as_of.isoformat()),
            ).fetchone()
            if row is not None and row["report_id"] not in cited:
                errors.append(f"Missing separate audit citation {row['report_id']}")
            observed.append(row)
        if (any(row is None or row["numerator"] is None or not row["denominator"] for row in observed)
                or sum(row["numerator"] for row in observed) > audit["max_count"]):
            return False
    return True


def recompute_secondary_bounds(request, groups, bounds, secondary_floor, errors) -> dict:
    verdicts = {}
    for bound in bounds:
        denominator = bound["denominator"]
        confirmed = bound["adjudicated"]
        numerator = bound["numerator"]
        if not (0 <= numerator <= confirmed <= denominator and denominator > 0):
            errors.append("Invalid bounded secondary cohort counts")
            continue
        pending = {
            pair for pair, deliveries in groups.items()
            if len(deliveries) == 1 and any(row["secondary_id"] and row["numerator"] is None and row["denominator"] == denominator
                   for row in deliveries)
        }
        if len(pending) != 1:
            errors.append("Bounded secondary audit could not be matched to one pending cohort")
            continue
        lower = Fraction(numerator * 100, denominator)
        upper = Fraction((numerator + bound["unresolved"]) * 100, denominator)
        target = Fraction(str(request.secondary_limit_pct))
        lower_is_better = request.secondary_operator == "<="
        outcomes = [(rate <= target if lower_is_better else rate >= target)
                    and (secondary_floor is None or rate >= secondary_floor) for rate in (lower, upper)]
        certain = outcomes[0] if outcomes[0] == outcomes[1] else None
        if secondary_floor is not None and lower_is_better and lower < secondary_floor and upper > target:
            certain = False if secondary_floor > target else None
        threshold_count = target * denominator / 100
        max_extra = (threshold_count.numerator // threshold_count.denominator - numerator
                     if lower_is_better else bound["unresolved"] if upper >= target else None)
        verdicts[pending.pop()] = SecondaryBound(
            lower if lower_is_better else upper, upper if lower_is_better else lower, max_extra, certain,
        )
    return verdicts


def check_portfolio(request, plan, portfolio, metrics, regions, rooms, errors) -> None:
    """Enumerate independent on/off choices and match their whole portfolio to the output."""
    options = portfolio["options"]
    affordable = {frozenset(): 0}
    account_limit = min(Fraction(portfolio["combined_limit"]), Fraction(str(request.secondary_limit_pct)))
    market_limit = None if portfolio["market_limit"] is None else Fraction(portfolio["market_limit"])
    for take in product((False, True), repeat=len(options)):
        legs = [leg for chosen, option in zip(take, options) if chosen for leg in option["legs"]]
        if not legs:
            continue
        if sum(leg["amount_cents"] for leg in legs) > request.budget_cents:
            continue
        reviews = sum(leg["denominator"] for leg in legs)
        misses = sum(leg["numerator"] for leg in legs)
        if Fraction(100 * misses, reviews) > account_limit:
            continue
        amounts = {}
        scope_totals = Counter()
        for leg in legs:
            match = [
                pair for pair, facts in metrics.items() if pair[1] == leg["ad_id"]
                and regions[pair[0]] == leg["region"] and facts["fundable"]
            ]
            if len(match) != 1 or match[0] in amounts:
                break
            pair = match[0]
            amount = leg["amount_cents"]
            if amount > metrics[pair]["cap_cents"] or (
                market_limit is not None and Fraction(100 * leg["numerator"], leg["denominator"]) > market_limit
            ):
                break
            amounts[pair] = amount
            scope_totals[pair[0]] += amount
        if len(amounts) == len(legs) and all(amount <= rooms[scope] for scope, amount in scope_totals.items()):
            affordable[frozenset(amounts.items())] = sum(leg["outcomes"] for leg in legs)
    selected = frozenset(((item.scope_id, item.ad_id), item.cents) for item in plan.allocations)
    if selected not in affordable:
        errors.append("Allocations do not match feasible, nonoverlapping whole portfolio options")
    elif affordable[selected] < max(affordable.values()):
        errors.append("Suboptimal plan under signed portfolio assumptions")


def objective(request: Request, metric: dict, amount: int, margin: int | None, rounded: bool) -> Fraction:
    if not rounded:
        return amount * metric["score"]
    whole = amount * metric["outcomes"] // metric["spend_cents"]
    if request.objective == "net_value":
        return Fraction(whole * margin - amount)
    return Fraction(whole)


def check_allocations(
    request, plan, expected, fixed, scope_rooms, budget, max_count, blocks_only,
    rounded, min_confirmed, min_projected, margins, errors,
) -> Fraction:
    spent = 0
    value = Fraction(0)
    scope_spend = Counter()
    seen = set()
    for item in plan.allocations:
        pair = item.scope_id, item.ad_id
        if type(item.cents) is not int or item.cents <= 0:
            errors.append(f"{pair} allocation should be positive integer cents")
            continue
        if pair in seen:
            errors.append(f"Duplicate booking {pair}")
        seen.add(pair)
        spent += item.cents
        scope_spend[item.scope_id] += item.cents
        metric = expected.get(pair)
        if metric is None:
            errors.append(f"{pair} is not an eligible campaign ad with visible evidence")
            continue
        if item.cents > metric["cap_cents"]:
            errors.append(f"{pair} exceeded independent pair cap")
        if (pair in fixed and item.cents != fixed[pair]) or (blocks_only and pair not in fixed):
            errors.append(f"{pair} violates the exact block price")
        if min_confirmed and (metric["outcomes"] or 0) < min_confirmed:
            errors.append(f"{pair} violates minimum outcomes of {min_confirmed}")
        if not metric["fundable"]:
            errors.append(f"{pair} failed independently recomputed fundability")
            continue
        whole = item.cents * metric["outcomes"] // metric["spend_cents"]
        if whole < min_projected:
            errors.append(f"{pair} violates minimum projected outcomes of {min_projected}")
        gain = objective(request, metric, item.cents, margins[pair], rounded)
        if gain <= 0:
            errors.append(f"{pair} has no positive booking value")
        value += gain
    if len(seen) > max_count:
        errors.append(f"Expected at most {max_count} allocations")
    if spent > budget:
        errors.append(f"Allocations exceed the spendable budget of {budget} cents")
    if type(plan.unallocated_cents) is not int or plan.unallocated_cents != request.budget_cents - spent:
        errors.append("Unallocated cents do not reconcile to the original budget")
    for scope, amount in scope_spend.items():
        if amount > scope_rooms.get(scope, 0):
            errors.append(f"{scope} exceeded independent shared scope cap")
    return value


def exact_objective(
    request, metrics, scope_rooms, fixed, margins, pairs, budget, count, rounded, min_projected,
    group_ads, group_limit,
) -> Fraction:
    """Enumerate booking orders. Linear awards need only try a binding capacity."""
    scopes = sorted({scope for scope, _ in pairs})
    scope_index = {scope: index for index, scope in enumerate(scopes)}

    @lru_cache(maxsize=None)
    def best(remaining: tuple, rooms: tuple, cash: int, slots: int, group_room: int | None) -> Fraction:
        result = Fraction(0)
        if not cash or not slots:
            return result
        for index, pair in enumerate(remaining):
            metric = metrics[pair]
            scope = scope_index[pair[0]]
            cap = min(metric["cap_cents"], rooms[scope], cash)
            shared = group_room is not None and pair[1] in group_ads
            if shared:
                cap = min(cap, group_room)
            if pair in fixed:
                prices = (fixed[pair],)
            elif rounded:
                spend, outcomes = metric["spend_cents"], metric["outcomes"]
                prices = ((i * spend + outcomes - 1) // outcomes
                          for i in range(max(1, min_projected), cap * outcomes // spend + 1))
            else:
                prices = (cap,)
            for price in prices:
                if not 0 < price <= cap or price * metric["outcomes"] // metric["spend_cents"] < min_projected:
                    continue
                value = objective(request, metric, price, margins[pair], rounded)
                if value <= 0:
                    continue
                used = rooms[:scope] + (rooms[scope] - price,) + rooms[scope + 1:]
                next_group_room = group_room - price if shared else group_room
                future = best(remaining[:index] + remaining[index + 1:], used,
                              cash - price, slots - 1, next_group_room)
                result = max(result, value + future)
        return result

    return best(tuple(pairs), tuple(scope_rooms[scope] for scope in scopes), budget, count, group_limit)
