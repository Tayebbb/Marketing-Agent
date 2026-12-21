import pytest

from datetime import date
from types import SimpleNamespace

from agent import policy, review
from agent.eligibility import Finding, assess
from evaluation.eligibility_benchmark import predict


def test_signal_scan_ignores_data_reports_and_reservation_boilerplate():
    assert not policy.restriction_signals("s", "The audit handoff records 0 misroutes among 98 checkouts.")
    assert not policy.restriction_signals("s", "Use these terms for this reservation only.")


def test_signal_scan_finds_unmatched_restriction():
    found = policy.restriction_signals(
        "s", "London talent clearance for the new overlay begins 2026-12-10. The existing booth cut remains approved.")
    assert found


def test_request_creative_restrictions_enter_review_but_metric_instructions_do_not():
    request = SimpleNamespace(
        case_id="case_x", as_of=date(2026, 12, 18),
        question="The storefront image must run in full because production is locked.",
    )
    scope = {"scope_id": "scope_x", "eligible": True}
    ad = {"ad_id": "ad_x", "ad_copy": "A test", "cta": "Learn more", "media_path": ""}
    finding = assess(request, scope, ad, [], [], [])
    assert finding.state == policy.REVIEW_REQUIRED and not finding.permits_spend

    metric_request = SimpleNamespace(
        case_id="case_y", as_of=date(2026, 12, 18),
        question="Count one paid order per customer after the ad runs.",
    )
    metric_finding = assess(metric_request, scope, ad, [], [], [])
    assert metric_finding.state == policy.CLEARED and metric_finding.permits_spend


def test_independent_scan_catches_asset_crop_and_ignores_conditional_test_note():
    from agent.verify_independent import independent_requirement_sentences

    crop = ("The creative team can ship a signed placement crop before the deadline: "
            "display only the top 76% of the image, and keep the copy and CTA unchanged.")
    assert independent_requirement_sentences(crop) == [crop]

    test_note = "Recommend a follow-up creative test only if the current cohort has a settled count of zero."
    assert not independent_requirement_sentences(test_note)


def test_blocked_is_final_even_with_human_approval():
    assert policy.legacy_state("blocked", True) == policy.BLOCKED


def test_unknown_mandatory_never_spends():
    assert policy.legacy_state("unknown", True) == policy.REVIEW_REQUIRED
    finding = Finding(status="unknown", mandatory=True, requirement="x", evidence=[])
    assert not finding.permits_spend


def test_review_id_is_stable():
    a = policy.review_id("c", "s", "a", "r", "t")
    assert a == policy.review_id("c", "s", "a", "r", "t") and a.startswith("rev_")


def test_resolution_requires_named_reviewer(tmp_path):
    conn = review.connect(tmp_path / "q.sqlite")
    with pytest.raises(Exception):
        review.resolve(conn, "rev_missing", "approve", "", "note")


def test_benchmark_applies_human_resolution_but_never_clears_a_blocked_finding():
    assert predict({
        "status": "unknown", "mandatory": True, "note": "", "resolution": "approved",
        "expected": policy.CLEARED,
    }) == policy.CLEARED
    assert predict({
        "status": "blocked", "mandatory": True, "note": "", "resolution": "approved",
        "expected": policy.BLOCKED,
    }) == policy.BLOCKED
