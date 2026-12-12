import csv
import json
from decimal import Decimal

import pytest

from agent import config
from agent.orchestrator import build_plan
from agent.serialize import HEADER, output_row

with (config.DATASET / "sample_output.csv").open(encoding="utf-8", newline="") as stream:
    WORKED_PLANS = list(csv.DictReader(stream))


def pair_index(items):
    return {(item["scope"]["scope_id"], item["ad_variant_id"]): item for item in items}


def test_worked_sample_coverage(samples):
    assert len(WORKED_PLANS) == len(samples) == 37
    assert {row["case_id"] for row in WORKED_PLANS} == samples.keys()


@pytest.mark.parametrize("expected", WORKED_PLANS, ids=[row["case_id"] for row in WORKED_PLANS])
def test_worked_sample(expected, samples, evidence_store):
    request = samples[expected["case_id"]]
    plan, trace = build_plan(request, evidence_store)
    assert trace["initial_verifier"].ok
    actual = dict(zip(HEADER, output_row(request, plan)))

    expected_allocations = json.loads(expected["allocations_json"])
    actual_allocations = json.loads(actual["allocations_json"])
    assert len(actual_allocations) == len(expected_allocations)
    assert pair_index(actual_allocations) == pair_index(expected_allocations)
    assert Decimal(str(actual["unallocated_budget_usd"])) == Decimal(expected["unallocated_budget_usd"])

    actual_items = json.loads(actual["decision_metrics_json"])
    expected_items = json.loads(expected["decision_metrics_json"])
    assert len(actual_items) == len(expected_items)
    actual_metrics = pair_index(actual_items)
    expected_metrics = pair_index(expected_items)
    assert actual_metrics.keys() == expected_metrics.keys()
    for pair, expected_metric in expected_metrics.items():
        for field in expected_metric.keys() - {"primary", "secondary"}:
            assert actual_metrics[pair][field] == expected_metric[field], (pair, field)
        for kind in ("primary", "secondary"):
            observed = actual_metrics[pair][kind]
            worked = expected_metric[kind]
            for field in worked.keys() - {"value"}:
                assert observed[field] == worked[field], (pair, kind, field)
            if worked["value"] is None:
                assert observed["value"] is None, (pair, kind)
            else:
                assert observed["value"] is not None, (pair, kind)
                difference = abs(Decimal(str(observed["value"])) - Decimal(str(worked["value"])))
                assert difference <= Decimal("0.01"), (pair, kind, observed["value"], worked["value"])
