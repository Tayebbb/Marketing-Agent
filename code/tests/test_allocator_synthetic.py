from datetime import date
from fractions import Fraction
from math import lcm
from random import Random

import pytest

from agent.allocator import allocate
from agent.limits import pair_cap, scope_room
from agent.metrics import compute_metrics
from agent.models import Allocation, BookingRules, CandidateEvidence, CandidateMetrics, EffectiveLimit, Request, Scope


def request(budget, objective="max_confirmed_outcomes"):
    return Request(
        "case", "campaign", "", date(2026, 12, 12), None, budget, objective, "order",
        800, 100, "returns", "<=", 10,
    )


def candidate(ad, cap, score=1, scope="S"):
    return CandidateMetrics(
        scope, ad, [f"delivery_{ad}"], 1000, 2, "confirmed", ["outcome-report_1"],
        0, 20, "confirmed", ["secondary-report_1"], 2, "confirmed", Fraction(0),
        "confirmed", True, cap, cap > 0, None if cap > 0 else "zero_cap", Fraction(score),
    )


def test_1_scope_spillover():
    pairs = [candidate("A", 6000, 2), candidate("B", 8000)]
    assert allocate(request(20000), pairs, {"S": 10000}) == [
        Allocation("S", "A", 6000), Allocation("S", "B", 4000),
    ]


def test_2_worse_ad_gets_only_shared_room():
    pairs = [candidate("A", 9000, 3), candidate("B", 9000, 2), candidate("C", 9000)]
    assert allocate(request(20000), pairs, {"S": 11000}) == [
        Allocation("S", "A", 9000), Allocation("S", "B", 2000),
    ]


def test_3_budget_binds_before_caps():
    pairs = [candidate("B", 7000), candidate("A", 3000, 2, "A")]
    assert allocate(request(4800), pairs, {"A": 5000, "S": 10000}) == [
        Allocation("A", "A", 3000), Allocation("S", "B", 1800),
    ]


def test_4_ties_are_stable_across_ten_shuffles():
    pairs = [candidate("B", 2000, scope="A"), candidate("A", 2000, scope="B"),
             candidate("A", 2000, scope="A")]
    expected = [Allocation("A", "A", 2000), Allocation("A", "B", 2000),
                Allocation("B", "A", 1000)]
    random = Random(4)
    for _ in range(10):
        random.shuffle(pairs)
        assert allocate(request(5000), pairs, {"A": 4000, "B": 2000}) == expected


def test_5_fractional_dollar_caps_reconcile():
    budget = 5001
    pairs = [candidate("A", 3333, 2), candidate("B", 1667)]
    result = allocate(request(budget), pairs, {"S": 5000})
    assert result == [Allocation("S", "A", 3333), Allocation("S", "B", 1667)]
    assert budget - sum(item.cents for item in result) == 1


@pytest.mark.parametrize(("policy", "ad_cap", "expected"), [
    ("uncapped", 3400, 3400), ("uncapped", None, 5000),
    ("exclude", 3400, 0), ("exclude", None, 0),
])
def test_6_null_scope_cap_policy(policy, ad_cap, expected):
    scope = Scope("S", "case", True, None, {})
    limit = EffectiveLimit("limit", ad_cap, None, "", "cap_only")
    cap = pair_cap(scope, limit, 5000, policy)
    pairs = [candidate("A", cap)]
    result = allocate(request(5000), pairs, {"S": scope_room(scope, 5000, policy)})
    assert sum(item.cents for item in result) == expected


def test_7_zero_operations_capacity_overrides_dollar_cap():
    scope = Scope("S", "case", True, 5000, {})
    limit = EffectiveLimit("limit", 3500, 0, "", "operational_capacity")
    cap = pair_cap(scope, limit, 5000, "uncapped")
    assert cap == 0
    assert allocate(request(5000), [candidate("A", cap)], {"S": 5000}) == []


def brute_force(pairs, rooms, budget, *, slots=None, fixed=None):
    """Enumerate all whole-dollar allocations and compare using a common score denominator."""
    eligible = [pair for pair in pairs if pair.fundable]
    scale = lcm(*(pair.score.denominator for pair in eligible))
    fixed = fixed or {}
    options = [
        (pair.scope_id, pair.cap_cents // 100, int(pair.score * scale),
         fixed.get((pair.scope_id, pair.ad_id)))
        for pair in eligible
    ]
    remaining = {scope: room // 100 for scope, room in rooms.items()}

    def visit(index, budget_left, slots_left):
        if index == len(options) or slots_left == 0:
            return 0
        scope, cap, score, block = options[index]
        room_before = remaining[scope]
        best = 0
        ceiling = min(cap, room_before, budget_left)
        choices = range(ceiling + 1) if block is None else (0, block) if block <= ceiling else (0,)
        for dollars in choices:
            remaining[scope] = room_before - dollars
            best = max(best, score * dollars + visit(
                index + 1, budget_left - dollars, slots_left - (dollars > 0),
            ))
        remaining[scope] = room_before
        return best

    return Fraction(visit(0, budget // 100, len(options) if slots is None else slots) * 100, scale)


def test_8_matches_brute_force_on_300_instances_for_both_linear_objectives():
    random = Random(20261212)
    for instance in range(300):
        budget = 100 * random.randint(0, 120)
        rooms = {
            str(index): 100 * random.randint(0, 50)
            for index in range(random.randint(1, 3))
        }
        inputs = []
        for index in range(random.randint(1, 4)):
            ad_id = str(index)
            inputs.append((
                CandidateEvidence(
                    random.choice(list(rooms)), ad_id, [ad_id], random.randint(3, 30) * 100,
                    random.randint(0, 12), "confirmed", [], 0, 20, "confirmed", [],
                ),
                100 * random.randint(0, 50),
            ))
        for objective in ("max_confirmed_outcomes", "net_value"):
            req = request(budget, objective)
            pairs = [compute_metrics(req, row, cap) for row, cap in inputs]
            score_by_pair = {(pair.scope_id, pair.ad_id): pair.score for pair in pairs}
            result = allocate(req, pairs, rooms, rules=BookingRules(max_allocations=len(pairs)))
            observed = sum(item.cents * score_by_pair[item.scope_id, item.ad_id] for item in result)
            assert observed == brute_force(pairs, rooms, budget), (instance, objective)
            assert sum(item.cents for item in result) <= budget
            assert all(item.cents % 100 == 0 for item in result)
            slots = instance % len(inputs) + 1
            block = pairs[instance % len(pairs)]
            block_key = block.scope_id, block.ad_id
            fixed_dollars = max(1, block.cap_cents // 100 - instance % 7)
            held = min(budget, (instance % 13) * 100)
            exact = allocate(req, pairs, rooms, rules=BookingRules(
                max_allocations=slots, fixed_prices={block_key: fixed_dollars * 100}, reserve_cents=held,
            ))
            actual_value = sum(item.cents * score_by_pair[item.scope_id, item.ad_id] for item in exact)
            assert actual_value == brute_force(
                pairs, rooms, budget - held, slots=slots, fixed={block_key: fixed_dollars},
            ), (instance, objective, "constrained")


def test_9_indivisible_optimum():
    pairs = [candidate("A", 10000, Fraction(2, 100)), candidate("B", 6000, Fraction(3, 100))]
    rules = BookingRules(fixed_prices={("S", "A"): 10000})
    assert allocate(request(10000), pairs, {"S": 10000}, rules=rules) == [Allocation("S", "A", 10000)]


def test_9_at_most_one_allocation():
    pairs = [candidate("A", 8000, 2), candidate("B", 6000)]
    assert allocate(request(10000), pairs, {"S": 10000},
                    rules=BookingRules(max_allocations=1)) == [Allocation("S", "A", 8000)]
