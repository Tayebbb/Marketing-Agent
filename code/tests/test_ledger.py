import threading
from types import SimpleNamespace

import pytest

from agent.llm.client import Responses
from agent.llm.decisions import Decisions
from agent.llm.ledger import BudgetExceeded, Ledger


def test_ledger_rejects_over_cap_and_releases(tmp_path):
    ledger = Ledger(tmp_path / "u.jsonl", stop_usd=1.0)
    ledger.reserve(0.6)
    with pytest.raises(BudgetExceeded):
        ledger.reserve(0.6)
    ledger.release(0.6)
    ledger.reserve(0.9)


def test_ledger_concurrent_reservations_never_exceed_cap(tmp_path):
    ledger = Ledger(tmp_path / "u.jsonl", stop_usd=1.0)
    granted = []

    def worker():
        try:
            ledger.reserve(0.1)
            granted.append(1)
        except BudgetExceeded:
            pass

    threads = [threading.Thread(target=worker) for _ in range(40)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(granted) <= 10


def test_settle_charges_reservation_when_usage_missing(tmp_path):
    ledger = Ledger(tmp_path / "u.jsonl", stop_usd=1.0)
    ledger.reserve(0.3)
    ledger.settle(0.3, {"status": "ok", "cost_usd": None})
    assert ledger.spent == pytest.approx(0.3) and ledger.reserved == pytest.approx(0)


def test_decisions_share_cap_with_responses(tmp_path):
    ledger = Ledger(tmp_path / "u.jsonl", stop_usd=0.0000001)
    calls = []
    client = SimpleNamespace(decisions=SimpleNamespace(create=lambda **k: calls.append(k)))
    decisions = Decisions(client, tmp_path / "u.jsonl", tmp_path / "cache", ledger=ledger)
    answers, call = decisions._ask("case_x", {"subjects": {"a": "b" * 5000}}, [{"name": "q", "type": "choice"}])
    assert not calls and call["error"] == "BudgetExceeded"
    assert Responses(client, tmp_path / "u.jsonl", ledger=ledger).ledger is ledger
