import json

import pytest

pytest.importorskip("fastapi", reason="The review UI is optional; install requirements-ui.txt")

import server
from agent import config


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """One real case planned into a temporary run, so the test needs no local trace archive."""
    from agent.db import Database, read_requests
    from agent.evidence import EvidenceStore
    from agent.orchestrator import build_plan
    from agent.serialize import output_row
    from agent.trace import write_case_trace

    directory = tmp_path_factory.mktemp("run")
    request = read_requests(config.DEFAULT_INPUT)[1]
    plan, trace = build_plan(request, EvidenceStore(Database(config.DATASET)))
    trace["final_row"] = list(output_row(request, plan))
    write_case_trace(directory, request.case_id, trace)
    (directory / "evaluation").mkdir()
    (directory / "evaluation" / "evaluation.md").write_text(
        f"| {request.case_id} | wrong amount | FAIL | budget_balance |\n## Case verdicts\n"
        f"| {request.case_id} | PASS | WARN | PASS | WARN | steps | a reason |\n", encoding="utf-8")
    return server.Run(directory, config.DATASET)


def test_detail_matches_the_shipped_row(run):
    (case_id, summary), = run.cases.items()
    detail = run.detail(case_id)
    row = json.loads((run.traces / f"{case_id}.json").read_text(encoding="utf-8"))["final_row"]
    assert sum(item["allocated_cents"] for item in detail["options"]) == summary["allocated_cents"]
    assert summary["budget_cents"] - summary["allocated_cents"] == round(float(row[2]) * 100)
    assert detail["rationale"] == row[7]
    assert all(item["ad_id"] in detail["ads"] for item in detail["options"])


def test_verdicts_ignore_the_mutation_table(run):
    verdict = next(iter(run.verdicts.values()))
    assert (verdict["overall"], verdict["decision"], verdict["reason"]) == ("WARN", "PASS", "a reason")


def test_media_stays_inside_the_dataset(run):
    assert run.media("ad_98")
    run.ads["ad_escape"] = {"media_path": "media/../ads.sqlite\n../code/main.py"}
    assert run.media("ad_escape") == []
    assert run.media("missing") == []


def test_every_route_is_read_only(run):
    app = server.create_app(run.traces)
    assert all(route.methods <= {"GET", "HEAD"} for route in app.routes if getattr(route, "methods", None))


def test_empty_run_is_refused(tmp_path):
    with pytest.raises(FileNotFoundError):
        server.Run(tmp_path, config.DATASET)
