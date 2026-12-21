import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

from agent import config
from agent.db import read_requests
from agent.llm.tools import CaseTools
from agent.orchestrator import build_plan
from agent.serialize import HEADER, output_row
from agent.trace import encode_trace_value
from evaluation.audit import EvidenceIndex, Verdict, audit_rollout_consistency
from evaluation.conformance import check_code_layout, report_errors
from evaluation.mutations import run_mutations
from evaluation.reports import token_cost, usage_report
from evaluation.semantic import fill_gaps, reusable_answers


def test_real_row_mutations(evidence_store):
    req = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == "case_37")
    plan, trace = build_plan(req, evidence_store)
    tools = CaseTools(req, evidence_store, plan, trace, {})
    tools.call("get_brief", {})
    tools.call("get_limits", {})
    for metric in plan.metrics:
        tools.call("get_metrics", {"ad": metric.ad_id, "scope": metric.scope_id})
    trace["tool_results"] = tools.results
    trace = json.loads(json.dumps(trace, default=encode_trace_value))
    row = dict(zip(HEADER, map(str, output_row(req, plan))))
    result = run_mutations(req, row, trace, row, EvidenceIndex(config.DATASET))
    assert result["control_verdict"] == "PASS"
    assert len(result["mutations"]) == 5
    assert all(item["caught"] for item in result["mutations"])


def test_offline_row_mutations_do_not_require_agent_tool_calls(evidence_store):
    req = next(row for row in read_requests(config.DEFAULT_INPUT) if row.case_id == "case_37")
    plan, trace = build_plan(req, evidence_store)
    trace = json.loads(json.dumps(trace, default=encode_trace_value))
    row = dict(zip(HEADER, map(str, output_row(req, plan))))
    result = run_mutations(req, row, trace, row, EvidenceIndex(config.DATASET))
    assert result["control_verdict"] != "FAIL"
    assert all(item["caught"] for item in result["mutations"])


def test_usage_report_handles_deterministic_runs_without_a_provider_ledger(tmp_path):
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    report, costs = usage_report(trace_dir, {"case_01": {"usage": {"model_calls": 0}}})
    assert "Deterministic offline run" in report
    assert "made no remote model calls" in report
    assert costs == {"scored": "0", "development": "0"}


def test_usage_report_attributes_replayed_ledger_to_its_original_run(tmp_path):
    trace_dir = tmp_path / "m7-replay"
    trace_dir.mkdir()
    (trace_dir / "usage.jsonl").write_text(json.dumps({
        "model": "gpt-6.2-sol", "purpose": "orchestration",
        "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.00001, "latency_ms": 100,
    }) + "\n", encoding="utf-8")
    (trace_dir / "m6_run.json").write_text(json.dumps({
        "stage": "M7", "source": "m4-scored", "model_calls": 0, "cost_usd": 0,
        "paid_ledger_seconds": None,
    }), encoding="utf-8")
    report, _ = usage_report(trace_dir, {"case_01": {"usage": {"model_calls": 0}}}, final_stage="M7")
    assert "m4-scored (inherited source ledger)" in report
    assert "## M7 final output" in report
    assert "made 0 additional API calls" in report


def test_rollout_conflict_and_condition_are_distinguished():
    index = SimpleNamespace(records={"scope_1": {"region": "California"}, "scope_2": {"region": "Mumbai"}})
    allocations = [{"ad_variant_id": "ad_1", "scope": {"scope_id": "scope_1"}}]
    accepted = Verdict("case_1")
    audit_rollout_consistency("If approval expires, do not launch ad_1. Do not fund ad_1 in scope_2.",
                              allocations, index, accepted)
    assert accepted.level("Decision") == "PASS"
    rejected = Verdict("case_1")
    audit_rollout_consistency("Hold launch today. Do not launch ad_1 solely because it received the allocation.",
                              allocations, index, rejected)
    assert rejected.level("Decision") == "FAIL"


def test_semantic_cache_only_matches_shipped_claims(tmp_path):
    answer = {"name": "claim_support.rationale.1", "type": "choice", "choice": "supported"}
    draft = {"rationale_claims": [{"text": "One report is pending.", "source_ids": ["case_1"]}]}
    trace = {"semantic_checks": {"checks": {answer["name"]: {"answer": answer}}},
             "responses": [{"items": [{"content": [{"type": "output_text", "text": json.dumps(draft)}]}]}]}
    row = {"rationale": "One report is pending. [case_1]", "creative_recommendations_json": [],
           "comparisons_json": []}
    assert reusable_answers(trace, row, None, tmp_path)[0] == {answer["name"]: answer}
    assert not reusable_answers(trace, {**row, "rationale": "Nothing is pending."}, None, tmp_path)[0]
    assert not reusable_answers({**trace, "used_baseline": True}, row, None, tmp_path)[0]


def test_semantic_gaps_cap_is_persistent_and_uses_only_fake_client(tmp_path):
    answer = {"type": "choice", "name": "claim_support.rationale.1", "choice": "supported"}
    provider = Mock(return_value=SimpleNamespace(answers=[answer]))
    factory = Mock(side_effect=lambda: nullcontext(SimpleNamespace(decisions=SimpleNamespace(create=provider))))
    cases = [(f"case_{number}", {"subjects": {"claim_support.rationale.1": str(number)}, "tool_results": []})
             for number in range(70)]
    path = tmp_path / "usage.jsonl"
    first = fill_gaps(cases, path, tmp_path / "cache", limit=2, client_factory=factory)
    second = fill_gaps(cases, path, tmp_path / "cache", limit=2, client_factory=factory)
    assert len(first) == 2 and first == second
    assert provider.call_count == 2 and factory.call_count == 1


def test_conformance_checks_duplicates_layout_and_secrets():
    evaluation = "| case_1 | PASS | PASS | WARN | WARN | inspected | unresolved |\n"
    usage = "Scored M4 run Provider Input Output Cached input per scored request"
    assert not report_errors(evaluation, usage, {"case_1"})
    assert any("duplicate" in issue for issue in report_errors(evaluation * 2, usage, {"case_1"}))
    files = {"main.py": b"", "agent/__init__.py": b"", "requirements.txt": b"",
             "README.md": b"Run python main.py.", "evaluation/evaluation.md": evaluation.encode(),
             "evaluation/usage_report.md": usage.encode(),
             "traces/case_1.json": b'{"request":{"case_id":"case_1"}}'}
    assert not check_code_layout(list(files), files.__getitem__, {"case_1"})
    files["dataset/file.txt"] = b"excluded"
    files["notes.txt"] = b"sk-proj-" + b"X" * 32
    errors = check_code_layout(list(files), files.__getitem__, {"case_1"})
    assert any("Excluded path" in error for error in errors)
    assert any("Possible credential" in error for error in errors)


def test_usage_reprices_cache_tokens_without_double_counting():
    row = {"model": config.RESPONSES_MODEL, "purpose": "repair", "cost_usd": 1,
           "input_tokens": 100, "cached_input_tokens": 20, "cache_write_tokens": 30, "output_tokens": 40}
    assert str(token_cost(row)) == "0.000577"
