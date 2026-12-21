from dataclasses import replace
from datetime import date
from fractions import Fraction
from types import SimpleNamespace

import pytest

from agent import config
from agent.db import read_requests
from agent.evidence import aggregate_pair, build_candidates, latest_visible
from agent.limits import select_effective_limit
from agent.metrics import compute_metrics
from agent.models import Allocation, CandidateEvidence, ReportPick
from agent.orchestrator import build_plan


def test_case_03_pending_revision_is_visible_and_final_is_future(samples, evidence_store):
    request = samples["case_03"]
    plan, trace = build_plan(request, evidence_store)
    expected = {
        "delivery_27": ("secondary-report_30", "secondary-report_31"),
        "delivery_37": ("secondary-report_41", "secondary-report_42"),
    }
    revised = build_candidates(replace(request, as_of=date(2026, 12, 12)), evidence_store)
    cited = {record["source_id"] for record in plan.evidence_refs}
    for delivery, (pending_id, final_id) in expected.items():
        pending = trace["evidence"]["secondary_picks"][delivery]
        assert (pending.report_id, pending.value, pending.status) == (pending_id, None, "pending")
        assert pending.reported_on == request.as_of
        assert pending.settles_on == date(2026, 12, 12)
        assert pending_id in cited and final_id not in cited
        final = revised.secondary[delivery]
        assert (final.report_id, final.value[0], final.status) == (final_id, 0, "confirmed")


@pytest.mark.parametrize(("case_id", "same_scope", "amounts", "room_after", "unallocated"), [
    ("case_16", "scope_93", [("ad_69", 3000), ("ad_70", 4500)], 0, 3600),
    ("case_26", "scope_70", [("ad_120", 2500), ("ad_117", 5000)], 3000, 0),
])
def test_sample_shared_capacity_spillover(
    case_id, same_scope, amounts, room_after, unallocated, samples, evidence_store,
):
    plan, trace = build_plan(samples[case_id], evidence_store)
    assert [item for item in plan.allocations if item.scope_id == same_scope] == [
        Allocation(same_scope, ad_id, cents) for ad_id, cents in amounts
    ]
    steps = [step for step in trace["allocator_decisions"] if step["scope_id"] == same_scope]
    assert steps[0]["scope_room_after_cents"] == steps[1]["scope_room_before_cents"]
    assert steps[1]["scope_room_after_cents"] == room_after
    assert sum(cents for _, cents in amounts) + room_after == trace["constraints"]["scope_room_cents"][same_scope]
    assert plan.unallocated_cents == unallocated


def test_limit_uses_latest_effective_then_reported_date_then_id():
    def row(report_id, effective, reported, reason="Approved", amount=10):
        return {
            "limit_id": f"ad-limit_{report_id}", "effective_on": f"2026-12-{effective:02}",
            "reported_on": f"2026-12-{reported:02}", "reason": reason,
            "max_spend_usd": amount, "remaining_capacity": 3,
        }

    rows = [
        row("01", 8, 10), row("02", 9, 10), row("03", 9, 9), row("04", 9, 10, amount=41),
        row("05", 10, 10, "Not approved for the current booking"), row("06", 10, 10, "Next-cycle quote"),
        row("07", 11, 10), row("08", 10, 11),
    ]
    effective, decisions = select_effective_limit(rows, date(2026, 12, 10))
    assert effective.limit_id == "ad-limit_04"
    assert effective.max_spend_cents == 4100
    assert effective.remaining_capacity == 3
    assert [item["decision"] for item in decisions] == [
        "superseded", "superseded", "superseded", "selected", "not_current", "not_current",
        "after_cutoff", "after_cutoff",
    ]


def test_release_not_current_limit_does_not_shadow_signed_terms(evidence_store):
    request = next(item for item in read_requests(config.DEFAULT_INPUT) if item.case_id == "case_59")
    rows = evidence_store.limits["scope_340", "ad_101"]
    for cutoff, reason in [(request.as_of, "after_cutoff"), (date(2026, 7, 25), "not_current")]:
        effective, decisions = select_effective_limit(rows, cutoff)
        assert effective.limit_id == "ad-limit_737"
        revision = next(item for item in decisions if item["limit_id"] == "ad-limit_738")
        assert revision["decision"] == reason


def test_numeric_suffix_tie_is_detected_for_both_report_types():
    cutoff = date(2026, 12, 11)
    for kind in ("outcome", "secondary"):
        def row(suffix, when, value):
            return {
                "report_id": f"{kind}-report_{suffix}", "delivery_id": "delivery_1",
                "reported_on": when, "settles_on": None, "count": value,
                "numerator": value, "denominator": 15,
            }

        rows = [
            row(10, "2026-12-11", 2), row(9, "2026-12-11", 1), row(11, "2026-12-12", 3),
            row(1, "2026-12-10", 4), row(2, "2026-12-10", 5),
        ]
        ties = []
        pick = latest_visible(rows, cutoff, kind, ties)
        assert pick.report_id == f"{kind}-report_10"
        assert pick.value == (2 if kind == "outcome" else (2, 15))
        assert len(ties) == 2
        assert ties[0]["selected_report_id"] is None
        assert ties[1]["report_ids"] == [f"{kind}-report_9", f"{kind}-report_10"]
        assert ties[1]["selected_report_id"] == pick.report_id


def test_candidate_selection_excludes_peer_wrong_campaign_future_and_ineligible(samples):
    request = samples["case_01"]

    def scope(scope_id, eligible):
        return dict.fromkeys(
            ["country", "region", "audience", "platform", "channel", "device", "os",
             "language", "age_band"],
        ) | {"scope_id": scope_id, "case_id": request.case_id, "eligible": eligible, "max_spend_usd": 50}

    def delivery(delivery_id, ad_id, scope_id, delivery_date="2026-06-05"):
        return {"delivery_id": delivery_id, "ad_id": ad_id, "scope_id": scope_id,
                "delivery_date": delivery_date, "spend_usd": 5.50}

    store = SimpleNamespace(
        scopes={request.case_id: [scope("S", 1), scope("I", 0)]},
        ads={
            "client": {"ad_source": "campaign", "campaign_id": request.campaign_id},
            "peer": {"ad_source": "peer", "campaign_id": request.campaign_id},
            "other": {"ad_source": "campaign", "campaign_id": "not-this-campaign"},
        },
        deliveries={
            "S": [delivery("eligible", "client", "S"), delivery("peer", "peer", "S"),
                  delivery("wrong-campaign", "other", "S"),
                  delivery("after", "client", "S", "2026-06-06")],
            "I": [delivery("ineligible", "client", "I")],
        },
        outcomes={}, secondary={}, funnel={},
    )
    snapshot = build_candidates(request, store)
    assert [(item.scope_id, item.ad_id, item.spend_cents) for item in snapshot.candidates] == [
        ("S", "client", 550),
    ]
    assert {item["delivery_id"]: item["reason"] for item in snapshot.excluded_deliveries} == {
        "peer": "not_campaign_ad", "wrong-campaign": "different_campaign",
        "after": "after_cutoff", "ineligible": "ineligible_scope",
    }


def test_pair_aggregation_requires_full_report_coverage_and_keeps_missing_distinct_from_zero():
    when = date(2026, 12, 10)
    deliveries = [{"delivery_id": key, "spend_usd": 10} for key in ("d1", "d2")]
    outcome = {"d1": ReportPick("o1", 0, when, None, "confirmed")}
    secondary = {
        "d1": ReportPick("s1", (0, 10), when, None, "confirmed"),
        "d2": ReportPick("s2", (6, 20), when, None, "confirmed"),
    }
    candidate = aggregate_pair("S", "A", deliveries, outcome, secondary)
    assert (candidate.spend_cents, candidate.outcomes, candidate.outcome_status) == (2000, None, "unavailable")
    assert (candidate.sec_num, candidate.sec_den) == (6, 30)
    assert aggregate_pair("S", "A", deliveries, {}, {}).outcome_status == "unavailable"
    assert aggregate_pair("S", "A", deliveries, {}, {}).sec_status == "unavailable"
    assert aggregate_pair("S", "A", deliveries, outcome, {"d1": secondary["d1"]}).sec_status == "unavailable"
    outcome["d2"] = ReportPick("o2", None, when, None, "pending")
    pending = aggregate_pair("S", "A", deliveries, outcome, secondary)
    assert pending.outcome_status == "pending"
    assert pending.outcomes is None
    assert pending.outcome_report_ids == ["o1", "o2"]


@pytest.mark.parametrize(("num", "den", "status"), [
    (None, 12, "pending"), (0, 0, "unavailable"), (None, None, "unavailable"),
    (0, 12, "confirmed"),
])
def test_secondary_report_states(num, den, status):
    when = date(2026, 12, 10)
    report = {"report_id": "secondary-report_1", "delivery_id": "delivery_1",
              "reported_on": when.isoformat(), "settles_on": None,
              "numerator": num, "denominator": den}
    pick = latest_visible([report], when, "secondary", [])
    assert pick.status == status
    assert pick.value == ((num, den) if status == "confirmed" else None)


def test_secondary_gate_uses_exact_rate_and_both_operators(samples):
    request = samples["case_01"]
    candidate = CandidateEvidence(
        "S", "A", ["d1"], 1100, 2, "confirmed", [], 1, 3, "confirmed", [],
    )
    for operator, limit, expected in [("<=", 33.33, False), (">=", 33.33, True), (">=", 33.34, False)]:
        metric = compute_metrics(
            replace(request, secondary_operator=operator, secondary_limit_pct=limit), candidate, 100,
        )
        assert metric.secondary_rate_pct == Fraction(100, 3)
        assert metric.meets_limit is expected
        assert metric.fundable is expected


def test_primary_zero_counts_and_net_economics(samples):
    request = replace(samples["case_01"], objective="max_confirmed_outcomes")
    candidate = CandidateEvidence(
        "S", "A", ["d1"], 1000, 0, "confirmed", [], 0, 12, "confirmed", [],
    )
    zero = compute_metrics(request, candidate, 100)
    assert (zero.primary_value, zero.primary_status, zero.fundable) == (0, "confirmed", False)
    undefined_cpo = compute_metrics(replace(request, objective="cost_per_outcome"), candidate, 100)
    assert (undefined_cpo.primary_value, undefined_cpo.primary_status) == (None, "unavailable")

    net = replace(request, objective="net_value", outcome_value_cents=600, incentive_cents=100)
    good = compute_metrics(net, replace(candidate, outcomes=3), 100)
    assert (good.primary_value, good.score, good.fundable) == (500, Fraction(1, 2), True)
    break_even = compute_metrics(net, replace(candidate, outcomes=2), 100)
    assert (break_even.primary_value, break_even.fundable) == (0, False)
    missing = compute_metrics(replace(net, outcome_value_cents=None), candidate, 100)
    assert (missing.primary_value, missing.primary_status, missing.fundable) == (None, "unavailable", False)
