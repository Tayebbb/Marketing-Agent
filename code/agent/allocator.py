from fractions import Fraction
from itertools import combinations, product
from math import ceil

from .models import Allocation, BookingRules, CandidateMetrics, Request, Scope


def allocate(
    request: Request, metrics: list[CandidateMetrics], scope_rooms: dict[str, int],
    *, decisions: list[dict] | None = None, rules: BookingRules | None = None,
) -> list[Allocation]:
    rules = rules or BookingRules()
    budget = max(0, request.budget_cents - rules.reserve_cents)
    ranked = sorted(
        (metric for metric in metrics if metric.fundable),
        key=lambda metric: (-metric.score, metric.scope_id, metric.ad_id),
    )
    if not (rules.fixed_prices or rules.blocks_only or rules.round_projection
            or rules.max_allocations is not None):
        return fill(ranked, scope_rooms, budget, decisions, rules=rules)
    return choose_booking(request, ranked, scope_rooms, budget, rules, decisions)


def fill(
    ranked: list[CandidateMetrics], scope_rooms: dict[str, int], budget_left: int,
    decisions: list[dict] | None = None,
    *, rules: BookingRules = BookingRules(), shared_room: int | None = None,
) -> list[Allocation]:
    rooms = scope_rooms.copy()
    group_room = rules.shared_cap_cents if shared_room is None else shared_room
    allocations = []
    for metric in ranked:
        room = rooms[metric.scope_id]
        amount = min(metric.cap_cents, room, budget_left)
        shared = group_room is not None and metric.ad_id in rules.shared_ad_ids
        if shared:
            amount = min(amount, group_room)
        if decisions is not None:
            decisions.append({
                "scope_id": metric.scope_id, "ad_id": metric.ad_id, "score": metric.score,
                "pair_room_before_cents": metric.cap_cents, "scope_room_before_cents": room,
                "budget_before_cents": budget_left, "allocated_cents": amount,
                "pair_room_after_cents": metric.cap_cents - amount,
                "scope_room_after_cents": room - amount, "budget_after_cents": budget_left - amount,
            })
        if amount > 0:
            allocations.append(Allocation(metric.scope_id, metric.ad_id, amount))
            rooms[metric.scope_id] -= amount
            budget_left -= amount
            if shared:
                group_room -= amount
    return allocations


def projected_outcomes(metric: CandidateMetrics, amount: int) -> int:
    return amount * metric.outcomes // metric.spend_cents


def booking_value(request: Request, metric: CandidateMetrics, amount: int, rounded: bool) -> Fraction:
    if not amount or not rounded:
        return amount * metric.score
    count = projected_outcomes(metric, amount)
    if request.objective == "net_value":
        margin = Fraction(metric.primary_value + metric.spend_cents, metric.outcomes)
        return margin * count - amount
    return Fraction(count)


def choose_booking(
    request: Request, ranked: list[CandidateMetrics], scope_rooms: dict[str, int],
    budget: int, rules: BookingRules, decisions: list[dict] | None,
) -> list[Allocation]:
    flexible = []
    discrete = []
    max_count = len(ranked) if rules.max_allocations is None else rules.max_allocations
    score_map = {(m.scope_id, m.ad_id): m for m in ranked}
    for pair, metric in score_map.items():
        cap = min(metric.cap_cents, scope_rooms[pair[0]], budget)
        if pair in rules.fixed_prices:
            prices = [rules.fixed_prices[pair]]
        elif rules.blocks_only:
            continue
        elif rules.round_projection:
            prices = [
                ceil(Fraction(outcomes * metric.spend_cents, metric.outcomes))
                for outcomes in range(max(1, rules.min_projected), projected_outcomes(metric, cap) + 1)
            ]
        else:
            flexible.append(metric)
            continue
        options = [0]
        for amount in dict.fromkeys(prices):
            count = projected_outcomes(metric, amount)
            value = booking_value(request, metric, amount, rules.round_projection)
            feasible = 0 < amount <= cap and count >= rules.min_projected and value > 0
            if decisions is not None:
                decisions.append({
                    "scope_id": pair[0], "ad_id": pair[1], "booking_cents": amount,
                    "projected_whole_outcomes": count, "objective_value": value,
                    "feasible": feasible,
                })
            if feasible:
                options.append(amount)
        discrete.append((pair, options))

    best: list[Allocation] = []
    best_key = (Fraction(0), (0,) * len(ranked))
    for choices in product(*(options for _, options in discrete)):
        fixed = [Allocation(*key, amount) for (key, _), amount in zip(discrete, choices) if amount]
        if len(fixed) > max_count or sum(choices) > budget:
            continue
        rooms = scope_rooms.copy()
        for item in fixed:
            rooms[item.scope_id] -= item.cents
        if any(room < 0 for room in rooms.values()):
            continue
        group_room = rules.shared_cap_cents
        if group_room is not None:
            group_room -= sum(item.cents for item in fixed if item.ad_id in rules.shared_ad_ids)
            if group_room < 0:
                continue
        slots = min(max_count - len(fixed), len(flexible))
        for subset in combinations(flexible, slots):
            fills = fill(subset, rooms, budget - sum(choices), rules=rules, shared_room=group_room)
            amounts = {(item.scope_id, item.ad_id): item.cents for item in (*fixed, *fills)}
            value = sum(
                booking_value(request, score_map[key], amount, rules.round_projection)
                for key, amount in amounts.items()
            )
            ranking = value, tuple(amounts.get(key, 0) for key in score_map)
            if ranking > best_key:
                best_key = ranking
                best = [Allocation(*key, amounts[key]) for key in score_map if key in amounts]
    if decisions is not None:
        decisions.append({"mode": "exact", "objective_total": best_key[0], "allocations": best})
    return best


def allocate_portfolio(
    request: Request, metrics: list[CandidateMetrics], scopes: dict[str, Scope],
    rooms: dict[str, int], portfolio: dict, decisions: list[dict],
) -> list[Allocation]:
    by_market = {
        (scopes[metric.scope_id].dims["region"], metric.ad_id): metric
        for metric in metrics if metric.fundable
    }
    best, best_outcomes = [], 0
    limit = min(Fraction(portfolio["combined_limit"]), Fraction(str(request.secondary_limit_pct)))
    market_limit = portfolio["market_limit"]
    options = portfolio["options"]
    for size in range(1, len(options) + 1):
        for selected in combinations(options, size):
            legs = [leg for option in selected for leg in option["legs"]]
            holdings = {}
            used_by_scope: dict[str, int] = {}
            eligible = True
            for leg in legs:
                metric = by_market.get((leg["region"], leg["ad_id"]))
                if metric is None or leg["amount_cents"] > metric.cap_cents:
                    eligible = False
                    break
                pair = metric.scope_id, metric.ad_id
                if pair in holdings:
                    eligible = False
                    break
                holdings[pair] = leg["amount_cents"]
                used_by_scope[pair[0]] = used_by_scope.get(pair[0], 0) + leg["amount_cents"]
            total_spend = sum(leg["amount_cents"] for leg in legs)
            count = sum(leg["outcomes"] for leg in legs)
            numerator = sum(leg["numerator"] for leg in legs)
            denominator = sum(leg["denominator"] for leg in legs)
            rate = Fraction(100 * numerator, denominator)
            eligible = (
                eligible and total_spend <= request.budget_cents and rate <= limit
                and all(amount <= rooms[scope] for scope, amount in used_by_scope.items())
                and (market_limit is None or all(
                    Fraction(100 * leg["numerator"], leg["denominator"]) <= Fraction(market_limit)
                    for leg in legs
                ))
            )
            decisions.append({
                "options": [item["name"] for item in selected], "booking_cents": total_spend,
                "projected_whole_outcomes": count, "projected_secondary_pct": rate,
                "projected_secondary_num": numerator, "projected_secondary_den": denominator,
                "feasible": eligible,
            })
            if eligible and count > best_outcomes:
                best = [Allocation(*pair, amount) for pair, amount in sorted(holdings.items())]
                best_outcomes = count
    return best
