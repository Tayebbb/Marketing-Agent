import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.config import DEFAULT_INPUT, RESPONSES_MODEL
from agent.db import read_requests
from agent.llm.client import BudgetExceeded, Responses
from agent.llm.loop import DRAFT, collect_draft, merge_draft, run_case
from agent.llm import run
from agent.llm.tools import CaseTools, quote_supported
from agent.orchestrator import build_plan
from agent.verify_independent import verify_independent


class Item(dict):
    def model_dump(self, **kwargs):
        return dict(self)


def test_responses_loop_returns_tool_output_and_replays_reasoning(evidence_store, samples):
    request = next(iter(samples.values()))
    plan, trace = build_plan(request, evidence_store)
    tools = CaseTools(request, evidence_store, plan, trace, {})
    draft = {key: [] for key in DRAFT["required"]}
    first_reply = SimpleNamespace(
        status="completed", output=[Item(type="reasoning", encrypted_content="opaque"),
                                     Item(type="function_call", name="get_brief", arguments="{}", call_id="call_1")],
    )
    final_reply = SimpleNamespace(status="completed", output=[], output_text=json.dumps(draft))
    responses = SimpleNamespace(create=Mock(side_effect=(first_reply, final_reply)))
    llm_trace = {"responses": []}
    assert collect_draft(responses, tools, RESPONSES_MODEL, llm_trace) == draft
    replay = responses.create.call_args.kwargs["input"]
    assert replay[1]["encrypted_content"] == "opaque"
    assert replay[-1]["call_id"] == "call_1"
    assert json.loads(replay[-1]["output"])["source_ids"] == [request.case_id]
    assert llm_trace["responses"][0]["items"][0]["type"] == "function_call"


def test_case_tool_rejects_cross_case_and_future_data(evidence_store, samples):
    request = next(iter(samples.values()))
    plan, trace = build_plan(request, evidence_store)
    tools = CaseTools(request, evidence_store, plan, trace, {})
    assert "error" in tools.call("get_brief", {"as_of": "2099-01-01"})
    assert "error" in tools.call("get_metrics", {"ad": "ad_99999", "scope": "scope_99999"})
    limits = tools.call("get_limits", {})["data"]["visible_notes"]
    assert all(max(row["reported_on"], row["effective_on"]) <= request.as_of.isoformat() for row in limits)


def test_merge_rejects_unknown_claim_source_and_preserves_amounts(evidence_store, samples):
    request = next(iter(samples.values()))
    plan, trace = build_plan(request, evidence_store)
    draft = {key: [] for key in DRAFT["required"]}
    draft["rationale_claims"].append({"text": "Treatment wins", "source_ids": ["ab-test_99999"]})
    merged, _, errors, _, _ = merge_draft(request, plan, draft, CaseTools(request, evidence_store, plan, trace, {}))
    assert any("ab-test_99999" in error for error in errors)
    assert merged.allocations == plan.allocations
    assert merged.metrics == plan.metrics


def test_quote_requires_exact_evidence_and_matching_value():
    sources = {"case_7": "The test costs $1,200 with setup."}
    quote = {"source_id": "case_7", "quote": "costs $1,200", "value": 1200}
    assert quote_supported(quote, sources)
    assert not quote_supported({**quote, "value": 200}, sources)
    assert not quote_supported({**quote, "quote": "The test will cost $1,200"}, sources)


def test_budget_stop_precedes_provider_call(tmp_path):
    create = Mock()
    wrapper = Responses(SimpleNamespace(responses=SimpleNamespace(create=create)), tmp_path / "usage.jsonl",
                        stop_usd=0.00001)
    with pytest.raises(BudgetExceeded):
        wrapper.create("case_test", "orchestration", RESPONSES_MODEL, input="hello")
    create.assert_not_called()


def test_agent_repairs_once_and_falls_back_if_evidence_remains_missing(evidence_store, samples):
    request = next(iter(samples.values()))
    baseline, trace = build_plan(request, evidence_store)
    draft = {key: [] for key in DRAFT["required"]}
    draft["rationale_claims"] = [{"text": "A fabricated change", "source_ids": ["ab-test_missing"]}]
    reply = SimpleNamespace(status="completed", output=[], output_text=json.dumps(draft))
    responses = SimpleNamespace(create=Mock(return_value=reply))
    decisions = SimpleNamespace(check_case=Mock(return_value={"escalate": False, "repair_questions": []}))
    plan = run_case(request, evidence_store, baseline, trace, responses, decisions, {}, {}, model=RESPONSES_MODEL)
    assert plan == baseline and trace["used_baseline"]
    assert responses.create.call_count == 2
    assert "ab-test_missing" in responses.create.call_args.kwargs["input"][1]["content"]


def test_case_secondary_target_is_not_a_parser_conflict(evidence_store, samples):
    request = next(iter(samples.values()))
    plan, trace = build_plan(request, evidence_store)
    draft = {key: [] for key in DRAFT["required"]}
    draft["constraint_decisions"] = [{
        "source_id": request.case_id, "quote": request.question.split(".")[0], "binding": True,
    }]
    _, _, _, conflicts, _ = merge_draft(request, plan, draft, CaseTools(request, evidence_store, plan, trace, {}))
    assert conflicts == []


def test_agent_checkpoint_resume_skips_completed_case(tmp_path, monkeypatch, evidence_store, samples):
    request = next(iter(samples.values()))
    fake_client = SimpleNamespace(decisions=SimpleNamespace(create=Mock()))
    context = Mock()
    context.__enter__ = Mock(return_value=fake_client)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=Mock(return_value=context)))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    def case(request, store, baseline, trace, *args, **kwargs):
        trace.update(used_baseline=False, agent_models=[RESPONSES_MODEL], disagreements=[],
                     verified_test_inputs=[], agent_errors=[])
        return baseline

    execute = Mock(side_effect=case)
    monkeypatch.setattr(run, "run_case", execute)
    for _ in range(2):
        assert run.run_agent([request], evidence_store, tmp_path / "run", tmp_path / "output.csv",
                             model=RESPONSES_MODEL, concurrency=1, budget=1, inspect_media=False) == 0
    execute.assert_called_once()
    fake_client.decisions.create.assert_not_called()


def test_independent_verifier_accepts_scoped_retrieved_comparison_without_m3_trigger(evidence_store):
    request = next(case for case in read_requests(DEFAULT_INPUT) if case.case_id == "case_41")
    baseline, trace = build_plan(request, evidence_store)
    tools = CaseTools(request, evidence_store, baseline, trace, {})
    comparison = tools.call("get_comparison", {"comparison_id": "ab-test_41"})
    draft = {key: [] for key in DRAFT["required"]}
    draft["selected_comparisons"] = [{
        "comparison_id": "ab-test_41", "finding": comparison["data"]["comparison"]["finding"],
        "source_ids": comparison["source_ids"],
    }]
    merged, _, errors, _, _ = merge_draft(request, baseline, draft, tools)
    assert not errors
    baseline_policy = verify_independent(request, merged, evidence_store.directory)
    assert any("lacks a comparison trigger" in error for error in baseline_policy.errors)
    returned_ids = tools.returned_ids | {item["source_id"] for item in baseline.evidence_refs}
    assert verify_independent(request, merged, evidence_store.directory, observed_source_ids=returned_ids).ok
