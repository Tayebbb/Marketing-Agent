import json
from pathlib import Path
from types import SimpleNamespace

from agent.llm.client import Responses
from agent.llm.ledger import Ledger
from evaluation.benchmark_decisions import run_sol


class FakeClient:
    def __init__(self):
        self.calls = 0
        self.responses = self

    def create(self, **params):
        self.calls += 1
        return SimpleNamespace(
            output_text='{"claim_support.rationale.1":"supported"}',
            status="completed",
            model=params["model"],
            usage={"input_tokens": 25, "output_tokens": 5,
                   "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
        )


def example():
    subject = "claim_support.rationale.1"
    return {
        "case_id": "case_1",
        "review": {"subjects": {subject: "A cited claim."}},
        "expected_issue": {subject: False},
    }


def test_sol_benchmark_uses_shared_metered_responses(tmp_path: Path):
    log = tmp_path / "usage.jsonl"
    client = FakeClient()
    ledger = Ledger(log, stop_usd=1)
    wrapper = Responses(client, log, ledger=ledger)
    answers, calls = run_sol(client, example(), log, wrapper)
    assert client.calls == 1
    assert answers["claim_support.rationale.1"]["choice"] == "supported"
    assert calls[0]["cost_usd"] is not None
    usage = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(usage) == 1
    assert usage[0]["service"] == "responses"
    assert usage[0]["purpose"] == "decision_benchmark_sol"


def test_sol_benchmark_budget_refusal_makes_no_api_call(tmp_path: Path):
    log = tmp_path / "usage.jsonl"
    client = FakeClient()
    ledger = Ledger(log, stop_usd=0.0000000001)
    wrapper = Responses(client, log, ledger=ledger)
    _, calls = run_sol(client, example(), log, wrapper)
    assert client.calls == 0
    assert calls[0]["status"] == "error"
    assert not log.exists()
