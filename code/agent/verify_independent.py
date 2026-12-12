"""Recompute the decision from read-only SQLite and compare it with the proposed plan."""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from fractions import Fraction
from functools import lru_cache
from itertools import product
from pathlib import Path

from .constraints import parse_limit_note, parse_question
from .models import ConstraintKind as Kind
from .models import Plan, Request, VerifyResult

TABLES = ("case_scopes", "ads", "delivery_report", "outcome_reports", "secondary_reports", "ad_limits")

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


def cents(value: float | str) -> int:
    return int(Decimal(str(value)) * 100)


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
        """
        SELECT l.* FROM ad_limits.ad_limits l JOIN case_scopes.case_scopes s USING (scope_id)
        WHERE s.case_id = :case AND s.eligible = 1
          AND l.effective_on <= :cutoff AND l.reported_on <= :cutoff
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
        ORDER BY l.effective_on DESC, l.reported_on DESC, l.limit_id DESC
        """,
        filters,
    ):
        key = row["scope_id"], row["ad_id"]
        if key in groups:
            limits.setdefault(key, row)
    return groups, scopes, limits


def recompute_metric(
    request: Request, deliveries: list[sqlite3.Row], pair_cap: int,
    margin_cents: int | None, minimum_outcomes: int = 0, secondary_floor: Fraction | None = None,
) -> dict:
    spend = sum(cents(row["spend_usd"]) for row in deliveries)
    outcomes = [row["outcomes"] for row in deliveries if row["outcome_id"] is not None]
    settled = outcomes and None not in outcomes
    count = sum(outcomes) if settled else None
    outcome_status = "confirmed" if settled else "pending" if outcomes else "unavailable"

    secondary = [(row["numerator"], row["denominator"]) for row in deliveries if row["secondary_id"]]
    if any(numerator is None and denominator for numerator, denominator in secondary):
        sec_status = "pending"
    elif not secondary or any(not denominator for _, denominator in secondary):
        sec_status = "unavailable"
    else:
        sec_status = "confirmed"
    numerator = denominator = rate = meets = None
    if sec_status == "confirmed":
        numerator = sum(n for n, _ in secondary)
        denominator = sum(d for _, d in secondary)
        rate = Fraction(100 * numerator, denominator)
        ceiling = Fraction(str(request.secondary_limit_pct))
        meets = rate <= ceiling if request.secondary_operator == "<=" else rate >= ceiling
        if secondary_floor is not None:
            meets = meets and rate >= secondary_floor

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
        primary_status == sec_status == "confirmed" and meets and count and count >= minimum_outcomes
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
    }


def verify_independent(
    request: Request, plan: Plan, directory: Path, *, policy: str = "uncapped",
    milestone: int = 2,
) -> VerifyResult:
    errors = []
    warnings = []
    directives = defaultdict(list)
    for item in parse_question(request):
        directives[item.kind].append(item.params)
    with closing(open_snapshot(directory)) as connection:
        groups, scopes, limits = read_snapshot(connection, request)
        check_citations(connection, request, plan, limits, errors)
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
    check_secondary_bounds(request, plan, groups, directives[Kind.SECONDARY_BOUND], errors)
    min_confirmed = max((item["count"] for item in directives[Kind.MIN_CONFIRMED_OUTCOMES]), default=0)
    secondary_floor = max(
        (Fraction(item["limit_pct"]) for item in directives[Kind.SECONDARY_FLOOR]), default=None,
    )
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
        expected[pair] = recompute_metric(request, deliveries, cap, margin, min_confirmed, secondary_floor)
        expected[pair]["fundable"] = expected[pair]["fundable"] and extra_clearances[pair]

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
    return VerifyResult(not errors, errors, warnings)


SOURCE_TABLES = {
    "delivery": ("delivery_report", "delivery_id", "delivery_date"),
    "outcome-report": ("outcome_reports", "report_id", "reported_on"),
    "secondary-report": ("secondary_reports", "report_id", "reported_on"),
    "ad-limit": ("ad_limits", "limit_id", "max(reported_on, effective_on)"),
    "scope": ("case_scopes", "scope_id", "NULL"),
    "ad": ("ads", "ad_id", "NULL"),
}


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
        source = SOURCE_TABLES.get(source_id.split("_", 1)[0])
        if source is None:
            errors.append(f"Unknown citation {source_id}")
            continue
        table, identity, visible_on = source
        row = connection.execute(
            f"SELECT {visible_on} FROM {table}.{table} WHERE {identity} = ?", (source_id,),
        ).fetchone()
        if row is None:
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


def check_secondary_bounds(request, plan, groups, bounds, errors) -> None:
    for bound in bounds:
        denominator = bound["denominator"]
        confirmed = bound["adjudicated"]
        numerator = bound["numerator"]
        if not (0 <= numerator <= confirmed <= denominator and denominator > 0):
            errors.append("Invalid bounded secondary cohort counts")
            continue
        pending = {
            pair for pair, deliveries in groups.items()
            if any(row["secondary_id"] and row["numerator"] is None and row["denominator"] == denominator
                   for row in deliveries)
        }
        if len(pending) != 1:
            errors.append("Bounded secondary audit could not be matched to one pending cohort")
            continue
        worst = Fraction(100 * (numerator + denominator - confirmed), denominator)
        if worst > Fraction(str(request.secondary_limit_pct)) and any(
            (item.scope_id, item.ad_id) in pending for item in plan.allocations
        ):
            errors.append("Allocation fails the required worst-case secondary limit")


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
