from dataclasses import replace
from fractions import Fraction

import pytest

from agent import config
from agent.db import read_requests
from agent.models import Allocation
from agent.orchestrator import build_plan
from agent.verify_independent import verify_independent


def test_recomputes_primary_value_from_raw_reports(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    assert verify_independent(request, plan, config.DATASET).ok
    metrics = [replace(plan.metrics[0], primary_value=Fraction(1)), *plan.metrics[1:]]
    verdict = verify_independent(request, replace(plan, metrics=metrics), config.DATASET)
    assert not verdict.ok
    assert any("primary_value" in error for error in verdict.errors)


def test_rejects_secondary_rate_inconsistent_with_counts(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    metric = replace(plan.metrics[0], secondary_rate_pct=Fraction(5))
    result = verify_independent(
        request, replace(plan, metrics=[metric, *plan.metrics[1:]]), config.DATASET,
    )
    assert any("secondary_rate_pct" in error for error in result.errors)


@pytest.mark.parametrize(("cents", "expected"), [
    (4500, "suboptimal"), (5501, "pair cap"), (18001, "budget"),
])
def test_rejects_worse_over_cap_and_over_budget_plans(cents, expected, samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    bad = replace(plan, allocations=[Allocation("scope_110", "ad_12", cents)],
                  unallocated_cents=request.budget_cents - cents)
    result = verify_independent(request, bad, config.DATASET)
    assert not result.ok
    assert any(expected in error.lower() for error in result.errors), result.errors


def test_rejects_peer_booking(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    peer = next(ad_id for ad_id, row in evidence_store.ads.items() if row["ad_source"] == "peer")
    bad = replace(plan, allocations=[Allocation("scope_110", peer, 100)],
                  unallocated_cents=request.budget_cents - 100)
    assert any("campaign ad" in err for err in verify_independent(request, bad, config.DATASET).errors)


def test_rejects_future_report_citation(samples, evidence_store):
    request = samples["case_03"]
    plan, _ = build_plan(request, evidence_store)
    bad = replace(plan, evidence_refs=[
        *plan.evidence_refs, {"source_id": "secondary-report_31", "detail": "Future final count."},
    ])
    result = verify_independent(request, bad, config.DATASET)
    assert any("cutoff" in err and "secondary-report_31" in err for err in result.errors)


def test_rejects_one_block_violation(evidence_store):
    request = next(item for item in read_requests(config.DEFAULT_INPUT) if item.case_id == "case_63")
    plan, _ = build_plan(request, evidence_store)
    bad = replace(plan, allocations=[Allocation("scope_345", "ad_29", 6200),
                                     Allocation("scope_345", "ad_28", 8300)], unallocated_cents=0)
    result = verify_independent(request, bad, config.DATASET)
    assert any("at most 1" in err for err in result.errors)
    assert any("exact block" in err for err in result.errors)


def test_rejects_minimum_outcome_violation(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    request = replace(request, question=request.question + " Require at least 14 confirmed outcomes.")
    result = verify_independent(request, plan, config.DATASET)
    assert any("minimum outcomes" in err for err in result.errors)


def test_comparison_arrays_may_be_populated_after_m2(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    later_plan = replace(plan, comparisons=[{"status": "proposed"}], creative_recs=[{"element": "copy"}])
    assert not verify_independent(request, later_plan, config.DATASET, milestone=2).ok
    assert verify_independent(request, later_plan, config.DATASET, milestone=3).ok
