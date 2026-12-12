from dataclasses import replace

import pytest

from agent import config
from agent.db import Database, read_requests
from agent.models import ConstraintKind
from agent.orchestrator import build_plan


@pytest.mark.parametrize(("limit_id", "family", "params"), [
    ("ad-limit_707", "indivisible_block", {"amount_cents": 13100}),
    ("ad-limit_737", "per_ad_value_override", {"value_cents": 920, "before_incentive": True}),
    ("ad-limit_767", "not_current", {"reason": "superseded"}),
    ("ad-limit_139", "future_window", {"reason": "next_release"}),
])
def test_limit_note_families(limit_id, family, params):
    from agent.constraints import parse_limit_note

    row = next(row for row in Database(config.DATASET).rows("ad_limits") if row["limit_id"] == limit_id)
    parsed = parse_limit_note(row)
    result = next(item for item in parsed if item.kind.value == family)
    assert result.span in row["reason"] and result.source_id == limit_id
    assert all(result.params[key] == value for key, value in params.items())


def test_question_directives_are_typed(samples):
    from agent.constraints import parse_question

    question = (
        "Book at most one complete block at its signed amount. No partial blocks. "
        "The reservations are full-budget alternatives. Require at least 13 confirmed outcomes. "
        "Round the projected count down to a whole outcome. Reserve $22.50 as unspent budget. "
        "Leave the budget unallocated if neither offers positive net value."
    )
    result = parse_question(replace(samples["case_01"], question=question))
    found = {item.kind.value: item for item in result}
    assert found["at_most_n_allocations"].params == {"count": 1}
    assert found["full_budget_alternatives"].params == {}
    assert found["min_confirmed_outcomes"].params == {"count": 13}
    assert found["reserve"].params == {"amount_cents": 2250}
    assert "projection_floor" in found
    assert "indivisible_block" in found
    assert "positive_net_value" in found
    assert all(item.span in question for item in result)


@pytest.mark.parametrize(("case_id", "ad", "budget"), [
    ("case_63", "ad_28", 13100), ("case_59", "ad_101", 13500),
])
def test_signed_options_are_selected_as_whole_bookings(case_id, ad, budget, evidence_store):
    request = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == case_id)
    plan, _ = build_plan(request, evidence_store)
    assert [(item.ad_id, item.cents) for item in plan.allocations] == [(ad, budget)]


def test_finance_overrides_resolve_all_blank_net_value_requests(evidence_store):
    requests = [row for row in read_requests(config.DEFAULT_INPUT)
                if row.objective == "net_value" and row.outcome_value_cents is None]
    assert len(requests) == 16
    for request in requests:
        plan, _ = build_plan(request, evidence_store)
        assert any(metric.primary_status == "confirmed" for metric in plan.metrics), request.case_id


def test_reconciles_the_whole_budget_when_no_booking_has_positive_net_value(evidence_store):
    request = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == "case_470")
    plan, trace = build_plan(request, evidence_store)
    assert all(item.primary_status == "confirmed" and item.primary_value < 0 for item in plan.metrics)
    assert not plan.allocations and plan.unallocated_cents == 13500
    assert trace["independent_verifier"].ok


@pytest.mark.parametrize(("case_id", "expected", "remainder"), [
    ("case_82", {"ad_135": 7200, "ad_136": 3800}, 1500),
    ("case_293", {"ad_13": 6000, "ad_12": 6000}, 0),
    ("case_442", {"ad_13": 4200, "ad_12": 5800}, 2000),
])
def test_shared_cap_and_indivisible_bundles(case_id, expected, remainder, evidence_store):
    request = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == case_id)
    plan, trace = build_plan(request, evidence_store)
    assert {item.ad_id: item.cents for item in plan.allocations} == expected
    assert plan.unallocated_cents == remainder
    assert trace["independent_verifier"].ok


def test_separate_routing_audit_is_cited(evidence_store):
    request = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == "case_382")
    plan, trace = build_plan(request, evidence_store)
    assert any(item["source_id"] == "secondary-report_1182" for item in plan.evidence_refs)
    assert trace["independent_verifier"].ok


def test_coverage_keeps_unknown_rules_visible(samples):
    from agent.coverage import build_coverage

    question = "Only release deferred funds once the accounting director signs Form Z."
    request = replace(samples["case_01"], question=question)
    report = build_coverage([request], Database(config.DATASET).rows("ad_limits"))
    assert report["unparsed_rule_like_count"] == 1
    assert any(item["text"] == question and item["source_id"] == request.case_id
               for item in report["unparsed"])
    assert any(item["source_id"] == "ad-limit_707" and item["parsed"][0]["kind"] == "indivisible_block"
               for item in report["limit_notes"])


def test_release_coverage_keeps_all_raw_notes_and_reviews_every_rule_like_sentence(samples):
    from agent.coverage import build_coverage

    notes = Database(config.DATASET).rows("ad_limits")
    report = build_coverage([*read_requests(config.DEFAULT_INPUT), *samples.values()], notes)
    assert report["request_count"] == 537
    assert report["limit_note_count"] == len(notes)
    assert report["unparsed"] == []
    assert report["unparsed_rule_like_count"] == 0


def test_holdback_limits_spendable_cash_but_reconciles_original_budget(samples, evidence_store):
    request = replace(samples["case_01"], question="Hold back $50 in reserve.")
    plan, trace = build_plan(request, evidence_store)
    assert sum(item.cents for item in plan.allocations) == 13000
    assert plan.unallocated_cents == 5000
    assert trace["independent_verifier"].ok


@pytest.mark.parametrize(("case_id", "worst", "meets", "winner"), [
    ("case_642", 2, True, "ad_191"), ("case_643", 3, None, "ad_107"),
])
def test_routing_bound_authorizes_only_an_actionable_range(case_id, worst, meets, winner, evidence_store):
    request = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == case_id)
    plan, trace = build_plan(request, evidence_store)
    bound = trace["constraints"]["secondary_bounds"][0]
    assert bound["worst_rate_pct"] == worst
    assert bound["passes_bound"] is (worst == 2)
    assert {item.ad_id for item in plan.allocations} == {winner}
    metric = next(item for item in plan.metrics if item.ad_id == "ad_191")
    assert (metric.secondary_status, metric.secondary_rate_pct, metric.meets_limit) == ("pending", None, meets)
    assert trace["independent_verifier"].ok


@pytest.mark.parametrize(("limit", "expected"), [(1, True), (2, None), (4, False)])
def test_bounded_lower_limit_equality_and_ambiguity(limit, expected, evidence_store):
    request = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == "case_643")
    request = replace(request, secondary_operator=">=", secondary_limit_pct=limit)
    plan, trace = build_plan(request, evidence_store)
    metric = next(item for item in plan.metrics if item.ad_id == "ad_191")
    assert metric.meets_limit is expected
    assert trace["constraints"]["secondary_bounds"][0]["worst_rate_pct"] == 1
    assert trace["independent_verifier"].ok
