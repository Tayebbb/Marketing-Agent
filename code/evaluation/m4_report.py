"""Compare M4 runs to the worked samples and deterministic M3 output."""

import argparse
import csv
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "dataset"
FROZEN = ROOT / "code" / "traces" / "m3-baseline" / "output.csv"


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        result = {row["case_id"]: row for row in reader}
        return reader.fieldnames, result


def pair_index(items):
    return {(item["scope"]["scope_id"], item["ad_variant_id"]): item for item in items}


def compare_samples(actual):
    _, worked = csv_rows(DATASET / "sample_output.csv")
    sample_ids = actual.keys() & worked.keys()
    if not sample_ids:
        return {"sample_cases": 0, "allocations": None, "metric_values": None}
    allocations = metrics = 0
    for case_id in sample_ids:
        received, expected = actual[case_id], worked[case_id]
        plan, targets = [pair_index(json.loads(row["allocations_json"])) for row in (received, expected)]
        allocations += plan == targets and Decimal(received["unallocated_budget_usd"]) == Decimal(
            expected["unallocated_budget_usd"]
        )
        actual_metrics, expected_metrics = [pair_index(json.loads(row["decision_metrics_json"]))
                                            for row in (received, expected)]
        for pair, target in expected_metrics.items():
            if pair not in actual_metrics:
                continue
            observed = actual_metrics[pair]
            extra_matches = all(observed.get(field) == target[field] for field in target.keys() - {"primary", "secondary"})
            for field in ("primary", "secondary"):
                left, right = observed[field], target[field]
                metadata = all(left.get(key) == right[key] for key in right.keys() - {"value"})
                difference = (left["value"] == right["value"] if None in (left["value"], right["value"]) else
                              abs(Decimal(str(left["value"])) - Decimal(str(right["value"]))) <= Decimal("0.01"))
                metrics += extra_matches and metadata and difference
    return {"sample_cases": len(sample_ids), "allocations": allocations, "metric_values": metrics}


def compare_m3(actual):
    _, baseline = csv_rows(FROZEN)
    common = sorted(actual.keys() & baseline.keys(), key=lambda case_id: int(case_id.split("_")[-1]))
    changed = Counter()
    examples = []
    for case_id in common:
        before, after = baseline[case_id], actual[case_id]
        cols = [field for field in before if before[field] != after[field]]
        changed.update(cols)
        old_comp, new_comp = (json.loads(row["comparisons_json"]) for row in (before, after))
        proposed_change = [item for item in old_comp if item["status"] == "proposed"] != [
            item for item in new_comp if item["status"] == "proposed"
        ]
        if proposed_change:
            changed["proposed_tests"] += 1
        if cols:
            examples.append({"case_id": case_id, "columns": cols, "proposal_changed": proposed_change,
                             "before": {field: before[field] for field in cols if field != "evidence_refs_json"},
                             "after": {field: after[field] for field in cols if field != "evidence_refs_json"}})
    examples.sort(key=lambda item: (-len(item["columns"]), int(item["case_id"].split("_")[-1])))
    return {"overlapping_rows": len(common), "column_deltas": dict(changed), "examples": examples[:10]}


def summarize(directory, csv_path):
    header, actual = csv_rows(csv_path)
    run = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    usage = [json.loads(line) for line in (directory / "usage.jsonl").read_text(encoding="utf-8").splitlines()]
    requests = [item for item in usage if item.get("status") == "ok" and item.get("cost_usd") is not None]
    case_time = Counter()
    for item in requests:
        case_time[item["case_id"]] += item["latency_ms"]
    return {**run, "header": header, "sample_match": compare_samples(actual), "m3_delta": compare_m3(actual),
            "median_request_ms": median(item["latency_ms"] for item in requests) if requests else None,
            "median_case_metered_ms": median(case_time.values()) if case_time else None,
            "total_cost_usd": sum(item.get("cost_usd") or 0 for item in usage)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("csv", type=Path)
    args = parser.parse_args()
    report = summarize(args.run_dir, args.csv)
    (args.run_dir / "comparison_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                                          encoding="utf-8")
    print(json.dumps({**report, "m3_delta": {key: value for key, value in report["m3_delta"].items()
                                            if key != "examples"}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
