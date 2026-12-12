import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.config import DECISIONS_MODEL
from agent.llm.decisions import CHECK_VERSION, Decisions, make_review, trigger_enabled
from evaluation.benchmark_decisions import CORPUS_PATH, summarize


def fake_decisions(tmp_path, selected):
    def create(**params):
        answers = []
        for question in params["questions"]:
            name = question["name"]
            choice = selected.get(name, "accept")
            if choice is None:
                answers.append({"name": name, "type": "refusal"})
            else:
                answers.append({"name": name, "type": "choice", "choice": choice,
                                "confidence": 0.9, "probabilities": [{"value": choice, "probability": 0.95}]})
        return SimpleNamespace(
            model=DECISIONS_MODEL, answers=answers,
            usage={"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 100},
                   "output_tokens": 4, "output_tokens_details": {"reasoning_tokens": 0}},
        )

    mock = Mock(side_effect=create)
    client = SimpleNamespace(decisions=SimpleNamespace(create=mock))
    return Decisions(client, tmp_path / "usage.jsonl", tmp_path / "cache"), mock


def calibration(recall=0.85, fpr=0.10, upper=None):
    stats = {"recall": recall, "false_positive_rate": fpr,
             "false_positive_rate_upper_bound": fpr if upper is None else upper}
    return {"status": "complete", "check_version": CHECK_VERSION,
            "models": {DECISIONS_MODEL: {"questions": {kind: stats for kind in ("claim_support", "test_fit", "route")}}}}


def test_case_questions_use_tool_evidence_and_preserve_refusals(tmp_path):
    draft = {
        "creative_recommendations": [{"reference": "First line", "source_id": "ad_13"}],
        "comparisons": [{"status": "analyzed", "finding": "Arm A improved", "comparison_id": "ab-test_5"},
                        {"status": "proposed", "decision_rule": "Switch when confirmed outcomes improve"}],
        "rationale_claims": ["The result is pending.", "Other evidence is settled."],
    }
    answers = {
        "claim_support.creative.1": "supported", "claim_support.comparison.1": "contradicted",
        "test_fit.proposal.2": "needs_repair", "claim_support.rationale.1": None,
        "claim_support.rationale.2": "insufficient_evidence",
    }
    decisions, create = fake_decisions(tmp_path, answers)
    trace = {"verifier_flags": ["verification_failed"], "disagreement_flags": ["binding_conflict"]}
    evidence = {"get_creative_facts": {"ad_id": "ad_13", "copy": "First line"}}
    result = decisions.check_case("case_5", draft, evidence, trace, report=calibration())
    assert trace["semantic_checks"] == result
    assert result["repair_questions"] == ["claim_support.comparison.1", "test_fit.proposal.2",
                                          "claim_support.rationale.2"]
    assert result["checks"]["claim_support.rationale.1"] == {
        "answer": {"name": "claim_support.rationale.1", "type": "refusal"}, "action": "WARN",
    }
    assert result["checks"]["claim_support.creative.1"]["answer"]["confidence"] == 0.9
    params = create.call_args.kwargs
    assert params["model"] == DECISIONS_MODEL
    part = params["input"][1]["content"][0]
    assert part["type"] == "input_json"
    assert part["data"]["tool_results"] == evidence
    assert part["data"]["subjects"]["route"]["deterministic_context"]["verifier_flags"] == ["verification_failed"]
    assert "verification_failed" in trace["verifier_flags"]
    assert len({question["name"] for question in params["questions"]}) == 6
    decisions.check_case("case_5", draft, evidence, trace, report=calibration())
    assert create.call_count == 2  # A refusal is retried on a subsequent review.


@pytest.mark.parametrize(("recall", "fpr", "upper", "enabled"), [
    (0.85, 0.10, None, True), (0.849, 0.10, None, False),
    (0.90, 0.101, None, False), (0.90, 0.05, 0.11, False),
])
def test_benchmark_thresholds(recall, fpr, upper, enabled, tmp_path):
    report = calibration(recall, fpr, upper)
    assert trigger_enabled(report, "route") is enabled
    decisions, _ = fake_decisions(tmp_path, {"route": "escalate", "claim_support.rationale.1": "contradicted"})
    result = decisions.check_case("case_5", {"rationale_claims": ["False premise"]}, {}, {}, report=report)
    assert result["escalate"] is enabled
    assert bool(result["repair_questions"]) is enabled
    assert result["checks"]["route"]["action"] == ("ESCALATE" if enabled else "WARN")


@pytest.mark.parametrize("choice", ["accept", "repair", "escalate", None])
def test_deterministic_escalation_remains_required(tmp_path, choice):
    decisions, _ = fake_decisions(tmp_path, {"route": choice})
    for report in (None, calibration()):
        result = decisions.check_case("case_5", {}, {}, {}, deterministic_escalation=True, report=report)
        assert result["escalate"] is True
        assert not result["repair_questions"]


def test_input_hash_cache_and_usage(tmp_path):
    decisions, create = fake_decisions(tmp_path, {})
    review = make_review({}, {"get_brief": "The test asks about copy."})
    answers, _ = decisions.evaluate("case_5", review)
    same, _ = decisions.evaluate("case_5", review)
    decisions.evaluate("case_5", make_review({}, {"get_brief": "Now the test asks about an image."}))
    assert answers == same
    assert create.call_count == 2
    records = [json.loads(line) for line in decisions.usage_path.read_text().splitlines()]
    assert [row["purpose"] for row in records] == ["decision"] * 3
    assert [row["status"] for row in records] == ["ok", "cache_hit", "ok"]
    assert records[0]["input_hash"] == records[1]["input_hash"] != records[2]["input_hash"]
    assert records[0]["cost_usd"] == pytest.approx(0.0001045)
    assert records[1]["cost_usd"] == 0


def test_api_error_is_logged_and_remains_advisory(tmp_path):
    decisions, create = fake_decisions(tmp_path, {})
    create.side_effect = RuntimeError("Sensitive provider details")
    result = decisions.check_case("case_5", {}, {}, {}, deterministic_escalation=True, report=calibration())
    assert result["escalate"]
    assert result["checks"]["route"] == {"action": "WARN", "answer": {"type": "missing"}}
    assert result["calls"][0]["status"] == "error"
    assert result["calls"][0]["cost_usd"] is None
    assert "Sensitive provider details" not in decisions.usage_path.read_text()


def test_visual_predicate_keeps_probability_and_does_not_trigger(tmp_path):
    decisions, create = fake_decisions(tmp_path, {})
    create.side_effect = None
    create.return_value = SimpleNamespace(answers=[{"type": "predicate", "name": "visual.frame", "probability": 0.2}])
    result = decisions.check_frame("case_5", "data:image/jpeg;base64,AA==", "Does the frame show a button?", {})
    assert result["answer"]["probability"] == 0.2
    assert result["action"] == "WARN"
    assert create.call_args.kwargs["input"][1]["content"][1]["type"] == "input_image"


def test_abstentions_are_not_counted_as_detections_or_clean_evidence():
    results = [{"answers": {"route": {"type": "refusal"}}, "expected_issue": {"route": expected},
                "expected_route": "escalate" if expected else "accept", "calls": []} for expected in (True, False)]
    summary = summarize(results)["questions"]["route"]
    assert summary["recall"] == summary["false_positive_rate"] == 0.0
    assert summary["false_positive_rate_upper_bound"] == 1.0


def test_exported_benchmark_contains_balanced_pairs():
    corpus = [json.loads(line) for line in CORPUS_PATH.read_text(encoding="utf-8").splitlines()]
    assert len({item["example_id"] for item in corpus}) == len(corpus) == 120
    assert sum(item["corrupted"] for item in corpus) == 60
    assert sum(item["head_to_head"] for item in corpus) == 24
    assert sum(item["expected_issue"]["route"] for item in corpus) == 10
    assert all(set(item["review"]["subjects"]) == set(item["expected_issue"]) for item in corpus)
