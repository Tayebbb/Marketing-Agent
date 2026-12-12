from copy import deepcopy
from dataclasses import replace

import pytest

from agent import config
from agent.db import read_requests
from agent.orchestrator import build_plan
from agent.verify_independent import verify_independent


def release(case):
    return next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == case)


def test_star_boston_arms_and_seattle_opening(samples, evidence_store):
    plan, trace = build_plan(samples["case_01"], evidence_store)
    analyzed, proposal = plan.comparisons
    assert (analyzed["status"], analyzed["comparison_id"], analyzed["arms"]) == (
        "analyzed", "ab-test_01", ["arm_01", "arm_02"],
    )
    assert [item["primary"]["value"] for item in analyzed["results"]] == [6, 9]
    assert [item["secondary"]["value"] for item in analyzed["results"]] == [12, 4]
    assert [item["secondary"]["meets_limit"] for item in analyzed["results"]] == [False, True]
    assert analyzed["varied"] == ["video attached versus text only"]
    assert proposal["status"] == "proposed"
    assert "estimated_cost_usd" not in proposal
    creative = plan.creative_recs[0]
    assert creative["ad_variant_id"] == "ad_13"
    assert creative["source_id"] == "video-segment_02" and creative["reference"] == "00:03–00:04"
    assert trace["independent_verifier"].ok


def test_cursor_starter_copy_is_a_controlled_proposal(samples, evidence_store):
    plan, trace = build_plan(samples["case_30"], evidence_store)
    proposal, = plan.comparisons
    assert proposal["status"] == "proposed" and proposal["varied"] == ["starter-test instruction"]
    assert set(proposal["held_fixed"]) == {"video", "audience", "placement", "budget"}
    assert "16%" in proposal["decision_rule"]
    recommendation, = plan.creative_recs
    assert recommendation["ad_variant_id"] == recommendation["source_id"] == "ad_137"
    assert "Run the assigned starter tests before you submit your review." in recommendation["proposed_change"]
    assert trace["independent_verifier"].ok


@pytest.mark.parametrize(("case", "cost", "balance", "fits"), [
    ("case_636", 50, 60, True), ("case_637", 50, 30, False),
    ("case_88", 50, 17, False), ("case_414", 60, 41, False),
])
def test_proposed_prices_and_explicit_deadline(case, cost, balance, fits, samples, evidence_store):
    request = samples[case] if case in samples else release(case)
    plan, trace = build_plan(request, evidence_store)
    proposal = next(row for row in plan.comparisons if row["status"] == "proposed")
    assert (proposal["estimated_cost_usd"], proposal["available_for_test_usd"], proposal["fits_budget"]) == (
        cost, balance, fits,
    )
    if case == "case_88":
        assert proposal["result_date"] == "2026-01-31"
        assert proposal["fits_deadline"] is True
    else:
        assert "fits_deadline" not in proposal
    if case == "case_637":
        assert proposal["per_arm_affordable_usd"] == 15 and proposal["shortfall_usd"] == 20
    assert trace["independent_verifier"].ok


@pytest.mark.parametrize(("case", "field", "bad_value"), [
    ("case_88", "estimated_cost_usd", 49), ("case_88", "fits_budget", True),
    ("case_88", "fits_deadline", False), ("case_88", "result_date", "2026-01-30"),
])
def test_verifier_rejects_tampered_proposal(case, field, bad_value, evidence_store):
    request = release(case)
    plan, _ = build_plan(request, evidence_store)
    comparisons = deepcopy(plan.comparisons)
    next(row for row in comparisons if row["status"] == "proposed")[field] = bad_value
    verdict = verify_independent(request, replace(plan, comparisons=comparisons), config.DATASET, milestone=3)
    assert not verdict.ok and any(field in message for message in verdict.errors)


def test_verifier_rejects_tampered_pooled_rate(evidence_store):
    request = release("case_412")
    plan, _ = build_plan(request, evidence_store)
    comparisons = deepcopy(plan.comparisons)
    comparison = next(row for row in comparisons if row["comparison_id"] == "ab-test_412")
    pooled = next(arm for arm in comparison["results"] if len(arm["delivery_ids"]) > 1)
    pooled["secondary"]["value"] = -1
    verdict = verify_independent(request, replace(plan, comparisons=comparisons), config.DATASET, milestone=3)
    assert not verdict.ok and any("ab-test_412" in error and "pooled" in error for error in verdict.errors)


def test_verifier_rejects_uncited_segment(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    uncited = replace(plan, evidence_refs=[item for item in plan.evidence_refs
                                           if item["source_id"] != "video-segment_02"])
    verdict = verify_independent(request, uncited, config.DATASET, milestone=3)
    assert not verdict.ok and any("video-segment_02" in error for error in verdict.errors)


def test_verifier_rejects_future_experiment_source(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    extra_ref = {"source_id": "ab-test_550", "detail": "A future trial."}
    verdict = verify_independent(
        request, replace(plan, evidence_refs=[*plan.evidence_refs, extra_ref]), config.DATASET, milestone=3,
    )
    assert not verdict.ok and any("ab-test_550" in error and "cutoff" in error for error in verdict.errors)


def test_verifier_rejects_wrong_bounded_verdict(evidence_store):
    request = release("case_642")
    plan, _ = build_plan(request, evidence_store)
    wrong = [replace(item, meets_limit=False) if item.ad_id == "ad_191" else item
             for item in plan.metrics]
    verdict = verify_independent(request, replace(plan, metrics=wrong), config.DATASET, milestone=3)
    assert not verdict.ok and any("meets_limit" in error for error in verdict.errors)


def test_verifier_rejects_optional_items_without_request_or_deciding_report(samples, evidence_store):
    request = samples["case_01"]
    plan, _ = build_plan(request, evidence_store)
    plain = replace(request, question="Allocate the budget using the verified outcomes.")
    verdict = verify_independent(plain, plan, config.DATASET, milestone=3)
    assert not verdict.ok
    assert any("trigger" in error for error in verdict.errors)


def test_proposal_uses_explicit_three_arms_and_one_time_fees(samples, evidence_store):
    request = replace(
        samples["case_30"],
        question="Propose a test with three arms at $20 per arm, a $5 setup fee and a $3 settlement fee.",
    )
    plan, trace = build_plan(request, evidence_store)
    proposal = next(row for row in plan.comparisons if row["status"] == "proposed")
    assert len(proposal["arms"]) == 3
    assert proposal["estimated_cost_usd"] == 68
    assert trace["independent_verifier"].ok
