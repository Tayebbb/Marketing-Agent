import csv
import hashlib
import json
from collections import Counter
from decimal import Decimal

import pytest

from agent import config
from agent.db import Database, read_requests, to_cents
from agent.models import Allocation
from agent import orchestrator
from agent.orchestrator import build_plan
from agent.serialize import usd
from main import main

EXPECTED_HEADER = (
    "case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,"
    "creative_recommendations_json,comparisons_json,evidence_refs_json,rationale"
)


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def test_custom_cli_input_output_filter_and_trace_path(tmp_path, monkeypatch):
    trace_root = tmp_path / "traces"
    monkeypatch.setattr(config, "TRACE_DIR", trace_root)
    sample_input = config.DATASET / "sample_marketing_requests.csv"
    custom_input = tmp_path / "custom requests.csv"
    custom_input.write_bytes(sample_input.read_bytes())
    path = tmp_path / "output folder" / "custom.csv"
    assert main([
        "--input", str(custom_input), "--output", str(path),
        "--cases", "case_03,case_01", "case_636", "--no-llm", "--run-id", "filtered",
    ]) == 0
    assert [row["case_id"] for row in csv_rows(path)] == ["case_01", "case_03", "case_636"]
    assert {trace.stem for trace in (trace_root / "filtered").glob("case_*.json")} == {
        "case_01", "case_03", "case_636",
    }
    assert (trace_root / "filtered" / "manifest.json").is_file()


def test_cli_rejects_writing_a_dataset_file(monkeypatch, tmp_path):
    fake_dataset = tmp_path / "dataset"
    monkeypatch.setattr(config, "DATASET", fake_dataset)
    with pytest.raises(SystemExit) as error:
        main(["--output", str(fake_dataset / "output.csv")])
    assert error.value.code == 2
    assert not fake_dataset.exists()


def test_database_open_is_read_only(monkeypatch):
    from agent import db

    connect = db.sqlite3.connect
    calls = []

    def check(path, *, uri):
        calls.append(path)
        assert uri is True
        assert path.startswith("file:") and path.endswith("?mode=ro")
        return connect(path, uri=uri)

    monkeypatch.setattr(db.sqlite3, "connect", check)
    assert Database(config.DATASET).rows("ads")
    assert len(calls) == 1


def test_money_serialization_preserves_decimal_cents():
    assert json.dumps([usd(328), usd(-469), usd(400), usd(3333)]) == "[3.28, -4.69, 4, 33.33]"


def test_verifier_detects_overbooking_and_falls_back(monkeypatch, samples, evidence_store):
    request = samples["case_16"]
    monkeypatch.setattr(
        orchestrator, "allocate",
        lambda *_args, **_kwargs: [Allocation("scope_93", "ad_69", 8000)],
    )
    plan, trace = build_plan(request, evidence_store)
    errors = trace["initial_verifier"].errors
    assert any("Pair cap exceeded" in error for error in errors)
    assert any("Shared scope capacity exceeded" in error for error in errors)
    assert trace["verifier"].ok
    assert plan.allocations == [] and plan.unallocated_cents == request.budget_cents
    assert "verification_failed" in plan.flags


def test_case_109_a1_changes_only_under_alternate_policy(evidence_store):
    request = next(item for item in read_requests(config.DEFAULT_INPUT) if item.case_id == "case_109")
    default, trace = build_plan(request, evidence_store)
    alternative, alt_trace = build_plan(request, evidence_store, null_scope_cap_policy="exclude")
    assert trace["assumptions"] == alt_trace["assumptions"] == ["A1"]
    assert trace["null_cap_scope_ids"] == ["scope_366"]
    assert "uncapped_scope" in default.flags
    assert {"source_id": "scope_366", "detail": "no scope cap recorded; provisional A1"} in default.evidence_refs
    assert "provisional A1" in default.rationale
    assert sum(item.cents for item in default.allocations if item.scope_id == "scope_366") == 6700
    assert all(item.scope_id != "scope_366" for item in alternative.allocations)
    assert alt_trace["initial_verifier"].ok


def test_case_148_effective_zero_capacity_excludes_pair(evidence_store):
    request = next(item for item in read_requests(config.DEFAULT_INPUT) if item.case_id == "case_148")
    plan, trace = build_plan(request, evidence_store)
    effective = next(limit["effective"] for limit in trace["evidence"]["limits"]
                     if (limit["scope_id"], limit["ad_id"]) == ("scope_721", "ad_46"))
    assert effective.limit_id == "ad-limit_181"
    assert effective.remaining_capacity == 0
    metric = next(item for item in plan.metrics if (item.scope_id, item.ad_id) == ("scope_721", "ad_46"))
    assert metric.cap_cents == 0 and not metric.fundable
    assert all((item.scope_id, item.ad_id) != ("scope_721", "ad_46") for item in plan.allocations)


def test_500_case_run_csv_traces_and_properties(tmp_path, monkeypatch, evidence_store):
    path = tmp_path / "full.csv"
    trace_root = tmp_path / "traces"
    monkeypatch.setattr(config, "TRACE_DIR", trace_root)
    assert main(["--no-llm", "--output", str(path), "--run-id", "full"]) == 0

    data = path.read_bytes()
    assert not data.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in data and data.endswith(b"\n")
    assert data.decode("utf-8").splitlines()[0] == EXPECTED_HEADER
    rows = csv_rows(path)
    expected = {item.case_id: item for item in read_requests(config.DEFAULT_INPUT)}
    assert len(rows) == len(expected) == 500
    assert [row["case_id"] for row in rows] == list(expected)
    assert {file.stem for file in (trace_root / "full").glob("case_*.json")} == expected.keys()
    manifest = json.loads((trace_root / "full" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["cases"] == list(expected)
    assert manifest["csv_sha256"] == hashlib.sha256(data).hexdigest()
    rebuilt = tmp_path / "rebuilt.csv"
    assert main(["--from-traces", str(trace_root / "full"), "--output", str(rebuilt)]) == 0
    assert rebuilt.read_bytes() == data

    db = Database(config.DATASET)
    raw_dates = {
        row["report_id"]: row["reported_on"]
        for table in ("outcome_reports", "secondary_reports") for row in db.rows(table)
    }
    raw_dates.update({
        row["limit_id"]: max(row["reported_on"], row["effective_on"])
        for row in db.rows("ad_limits")
    })
    raw_dates.update({row["delivery_id"]: row["delivery_date"] for row in db.rows("delivery_report")})
    raw_dates.update({row["segment_report_id"]: row["reported_on"]
                      for row in db.rows("video_segment_metrics")})
    raw_dates.update({row["ad_id"]: "0001-01-01" for row in db.rows("ads")})
    for assignment in db.rows("ab_tests"):
        key = assignment["comparison_id"]
        publication = assignment["reported_on"]
        raw_dates[key] = min(raw_dates.get(key, publication), publication)
    null_cases = 0
    tie_count = 0
    for row in rows:
        request = expected[row["case_id"]]
        cutoff = request.as_of.isoformat()
        scopes = {scope["scope_id"]: scope for scope in evidence_store.scopes[request.case_id]}
        arrays = {}
        for key, cell in row.items():
            if key.endswith("_json"):
                array = json.loads(cell)
                assert isinstance(array, list) and all(isinstance(item, dict) for item in array)
                assert json.dumps(array, ensure_ascii=False, separators=(",", ":")) == cell
                arrays[key] = array
        assert all(item["status"] in {"analyzed", "proposed"} for item in arrays["comparisons_json"])
        assert row["rationale"].strip()

        trace_path = trace_root / "full" / f"{request.case_id}.json"
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        assert trace["initial_verifier"]["ok"] and trace["verifier"]["ok"]
        assert trace["independent_verifier"]["ok"] and not trace["independent_verifier"]["warnings"]
        assert trace["usage"]["model_calls"] == 0
        null_cases += "A1" in trace["assumptions"]
        tie_count += trace["a2_same_date_tie_count"]

        refs = {item["source_id"] for item in arrays["evidence_refs_json"]}
        assert request.case_id in refs
        for source in refs - {request.case_id} - scopes.keys():
            assert raw_dates[source] <= cutoff, (request.case_id, source)
        assert all({item["source_id"], item["ad_variant_id"]} <= refs
                   for item in arrays["creative_recommendations_json"])
        assert all(item["comparison_id"] in refs for item in arrays["comparisons_json"]
                   if item["status"] == "analyzed")

        metrics = arrays["decision_metrics_json"]
        pairs = [(item["scope"]["scope_id"], item["ad_variant_id"]) for item in metrics]
        assert pairs == sorted(set(pairs))
        for item in metrics:
            for kind in ("primary", "secondary"):
                metric = item[kind]
                assert metric["status"] in {"confirmed", "pending", "unavailable"}
                if metric["status"] == "confirmed":
                    assert type(metric["value"]) in (int, float)
                else:
                    assert metric["value"] is None
                    if kind == "secondary" and "worst_case_pct" not in metric:
                        assert metric["meets_limit"] is None

        by_scope = Counter()
        seen_pairs = set()
        for allocation in arrays["allocations_json"]:
            scope = allocation["scope"]["scope_id"]
            ad = allocation["ad_variant_id"]
            pair = scope, ad
            assert pair in pairs and pair not in seen_pairs
            seen_pairs.add(pair)
            dollars = allocation["allocation_usd"]
            assert type(dollars) in (int, float) and dollars > 0
            if dollars == int(dollars):
                assert type(dollars) is int
            cents = to_cents(dollars)
            assert scopes[scope]["eligible"] == 1
            assert evidence_store.ads[ad]["ad_source"] == "campaign"
            assert evidence_store.ads[ad]["campaign_id"] == request.campaign_id
            visible_limits = [
                cap for cap in evidence_store.limits.get(pair, [])
                if cap["reported_on"] <= cutoff and cap["effective_on"] <= cutoff
                and "next-cycle" not in cap["reason"].lower()
                and "not approved for the current booking" not in cap["reason"].lower()
            ]
            if visible_limits:
                effective = max(visible_limits, key=lambda cap: (
                    cap["effective_on"], cap["reported_on"], cap["limit_id"],
                ))
                assert effective["limit_id"] in refs and effective["remaining_capacity"] != 0
                if effective["max_spend_usd"] is not None:
                    assert cents <= to_cents(effective["max_spend_usd"])
            by_scope[scope] += cents
        for scope, spent in by_scope.items():
            max_spend = scopes[scope]["max_spend_usd"]
            if max_spend is not None:
                assert spent <= to_cents(max_spend)
        left = Decimal(row["unallocated_budget_usd"])
        assert left >= 0
        assert left * 100 + sum(by_scope.values()) == request.budget_cents
    assert null_cases == 73 and tie_count == 0
