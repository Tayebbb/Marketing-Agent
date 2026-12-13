import hashlib
import json
from dataclasses import replace

import pytest

from agent import config
from agent.db import read_requests
from agent.eligibility import frames_for
from agent.models import Allocation
from agent.orchestrator import build_plan
from agent.replay import from_traces
from agent.serialize import output_row, write_csv
from agent.verify_independent import verify_independent
from evaluation.derived import derived_values


def scored(case_id):
    return next(request for request in read_requests(config.DEFAULT_INPUT) if request.case_id == case_id)


def observed(ad, store, text, **overrides):
    return {
        "ad_id": ad, "media_path": store.ads[ad]["media_path"],
        "generic": {"observations": [{"frame_ms": 0, "on_screen_text": [text], "visible_objects": [], **overrides}]},
    }


@pytest.mark.parametrize(("windows", "expected"), [([], [0, 1000, 2000]), ([(1000, 2000)], [1000])])
def test_video_frames_are_retained_without_segment_metadata(windows, expected):
    ad = {"ad_id": "ad_1", "media_path": "clip.mp4"}
    artwork = [{**ad, "generic": {"observations": [
        {"frame_ms": timestamp, "on_screen_text": [], "visible_objects": []}
        for timestamp in (-1, 0, 1000, 2000)
    ]}}]
    assert [frame.frame_ms for frame in frames_for(ad, artwork, windows)] == expected


def test_blocked_asset_is_removed_before_allocator_and_verifier_rejects_it(evidence_store):
    req = scored("case_516")
    art = [observed("ad_09", evidence_store, "Apple Watch Series 12"),
           observed("ad_11", evidence_store, "AirPods Max 2")]
    plan, trace = build_plan(req, evidence_store, artwork=art)
    assert [item.ad_id for item in plan.allocations] == ["ad_11"]
    finding = next(item["finding"] for item in trace["eligibility"] if item["ad_id"] == "ad_09")
    assert finding.status == "blocked" and any(source.kind == "served_artwork" for source in finding.evidence)
    assert trace["verifier"].ok and trace["independent_verifier"].ok
    corrupted = replace(plan, allocations=[Allocation(plan.allocations[0].scope_id, "ad_09", req.budget_cents)],
                        unallocated_cents=0)
    verdict = verify_independent(req, corrupted, config.DATASET, artwork=art)
    assert not verdict.ok and any("Creative clearance prohibits" in error for error in verdict.errors)


def test_missing_mandatory_clearance_holds_budget(evidence_store):
    req = scored("case_516")
    plan, trace = build_plan(req, evidence_store, artwork=[])
    assert plan.unallocated_cents == req.budget_cents and not plan.allocations
    assert all(item["finding"].status == "unknown" and not item["finding"].permits_spend
               for item in trace["eligibility"])
    assert trace["independent_verifier"].ok


def test_signed_note_cannot_be_labeled_served_artwork(evidence_store):
    req = scored("case_52")
    plan, _ = build_plan(req, evidence_store, artwork=[])
    forged = {"source_id": "ad-limit_703", "detail": "[served_artwork] Frame 0 ms. Verified crop."}
    result = verify_independent(req, replace(plan, evidence_refs=[*plan.evidence_refs, forged]),
                                config.DATASET, artwork=[])
    assert not result.ok and any("Typed evidence kind" in error for error in result.errors)


def test_visual_reference_cannot_be_borrowed_from_another_ad(evidence_store):
    req = scored("case_305")
    art = [observed("ad_213", evidence_store, "Anchoring furniture keeps homes safer"),
           observed("ad_212", evidence_store, "Demonstration", visible_objects=["tilted dresser", "drawers pulled open"])]
    plan, _ = build_plan(req, evidence_store, artwork=art)
    rec = {"ad_variant_id": "ad_213", "element": "Served artwork headline", "source_id": "ad_212",
           "reference": "Demonstration", "proposed_change": "Keep the signed headline."}
    result = verify_independent(req, replace(plan, creative_recs=[rec]), config.DATASET, artwork=art)
    assert not result.ok and any("Served artwork reference" in error for error in result.errors)


def test_first_flavor_variable_cannot_be_replaced_with_copy(evidence_store):
    req = scored("case_100")
    plan, _ = build_plan(req, evidence_store, artwork=[])
    proposed = next(item for item in plan.comparisons if item["status"] == "proposed")
    assert proposed["varied"] == ["First-flavor shot"]
    corrupt = {**proposed, "arms": ["Old text", "New text"]}
    result = verify_independent(req, replace(plan, comparisons=[corrupt]), config.DATASET, artwork=[])
    assert not result.ok and any("first-flavor shot" in error for error in result.errors)


def test_reconstruction_is_byte_identical_and_checks_hash(tmp_path, evidence_store):
    request = scored("case_100")
    plan, _ = build_plan(request, evidence_store, artwork=[])
    expected, rebuilt = tmp_path / "expected.csv", tmp_path / "rebuilt.csv"
    row = list(output_row(request, plan))
    write_csv(expected, [row])
    trace = {"final_row": row, "independent_verifier": {"ok": True}, "verifier": {"ok": True}}
    case_file = tmp_path / "case_100.json"
    case_file.write_text(json.dumps(trace), encoding="utf-8")
    (tmp_path / "manifest.json").write_text(json.dumps({
        "cases": ["case_100"], "csv_sha256": hashlib.sha256(expected.read_bytes()).hexdigest(),
    }), encoding="utf-8")
    from_traces(tmp_path, rebuilt)
    assert rebuilt.read_bytes() == expected.read_bytes()
    trace["final_row"][-1] += " Mutated."
    case_file.write_text(json.dumps(trace), encoding="utf-8")
    with pytest.raises(ValueError, match="hash"):
        from_traces(tmp_path, rebuilt)


def test_derived_currency_and_percentage_have_separate_units():
    req = scored("case_100")
    metrics = [
        {"ad_variant_id": "ad_127", "scope": {"scope_id": "scope_1"}, "spend_usd": 100,
         "qualifying_outcomes": 10, "secondary": {"numerator": 1, "denominator": 20}},
        {"ad_variant_id": "ad_127", "scope": {"scope_id": "scope_2"}, "spend_usd": 200,
         "qualifying_outcomes": 25, "secondary": {"numerator": 2, "denominator": 20}},
    ]
    row = {"decision_metrics_json": metrics, "allocations_json": [], "comparisons_json": [], "evidence_refs_json": []}
    from types import SimpleNamespace
    dollars, percentages = derived_values(req, row, SimpleNamespace(records={}))
    assert any(round(value, 2) == pytest.approx(8.57) for value in dollars)
    assert 7.5 in percentages and 7.5 not in dollars
