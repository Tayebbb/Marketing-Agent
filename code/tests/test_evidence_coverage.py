from types import SimpleNamespace

from agent.orchestrator import build_plan
from agent.verify_independent import independent_requirement_sentences, recompute_metric


def test_independent_recompute_marks_partial_delivery_cohorts_unavailable():
    request = SimpleNamespace(objective="max_confirmed_outcomes", secondary_operator="<=",
                              secondary_limit_pct=8)
    rows = [
        {"delivery_id": "delivery_1", "spend_usd": 10, "outcome_id": "outcome-report_1", "outcomes": 4,
         "secondary_id": "secondary-report_1", "numerator": 1, "denominator": 20},
        {"delivery_id": "delivery_2", "spend_usd": 10, "outcome_id": None, "outcomes": None,
         "secondary_id": None, "numerator": None, "denominator": None},
    ]
    result = recompute_metric(request, rows, pair_cap=1000, margin_cents=None)
    assert result["outcome_status"] == result["primary_status"] == "unavailable"
    assert result["outcomes"] is None
    assert result["secondary_status"] == result["sec_status"] == "unavailable"
    assert result["fundable"] is False


def test_pending_report_does_not_make_missing_cohort_members_confirmed():
    request = SimpleNamespace(objective="max_confirmed_outcomes", secondary_operator="<=",
                              secondary_limit_pct=8)
    rows = [
        {"delivery_id": "delivery_1", "spend_usd": 10, "outcome_id": "outcome-report_1", "outcomes": None,
         "secondary_id": "secondary-report_1", "numerator": None, "denominator": 10},
        {"delivery_id": "delivery_2", "spend_usd": 10, "outcome_id": None, "outcomes": None,
         "secondary_id": None, "numerator": None, "denominator": None},
    ]
    result = recompute_metric(request, rows, pair_cap=1000, margin_cents=None)
    assert result["outcome_status"] == result["secondary_status"] == "pending"
    assert result["fundable"] is False


def test_independent_raw_source_scan_catches_negation_and_advice_but_not_no_restriction():
    assert independent_requirement_sentences("This footage was never previously cleared by legal.")
    assert independent_requirement_sentences("Counsel advised against running the footage.")
    assert independent_requirement_sentences(
        "London talent clearance for the new overlay begins 2026-12-10."
    )
    assert independent_requirement_sentences("There are no restrictions on this ad.") == []
    assert independent_requirement_sentences(
        "Explain why the pending Seattle text result cannot change today's booking."
    ) == []
    assert independent_requirement_sentences("The creative campaign begins next week.") == []


def test_plan_trace_includes_independently_rebuilt_evidence_coverage(evidence_store, samples):
    request = samples["case_01"]
    _, trace = build_plan(request, evidence_store)
    coverage = trace["evidence_coverage"]
    assert coverage["expected"]
    assert {"retrieved", "confirmed", "pending", "unavailable", "excluded", "missing_mandatory"} <= coverage.keys()
    assert all(item["status"] in {"retrieved", "confirmed", "pending", "unavailable"}
               for item in coverage["expected"])
