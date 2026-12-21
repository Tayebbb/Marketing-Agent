"""Labeled 3-state eligibility benchmark for the central policy (offline, deterministic).

Labels were written by the M7 architect from the authority rules, not by the policy under test. The held-out
split uses whole policy families that no dev example shares. Run: python evaluation/eligibility_benchmark.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import policy  # noqa: E402
from agent.eligibility import Finding  # noqa: E402

STATES = (policy.CLEARED, policy.BLOCKED, policy.REVIEW_REQUIRED)


def predict(example, additional_flags=()):
    finding = Finding(status=example["status"], mandatory=example["mandatory"], requirement="creative requirement",
                      evidence=[])
    signals = policy.restriction_signals("note", example["note"])
    flags = (*example.get("model_flags", ()), *additional_flags)
    original = policy.decide("c", "s", "a", finding, signals, example.get("model_flags", ()))
    resolutions = ({original.review_id: {"status": example["resolution"], "reviewer": "benchmark"}}
                   if example.get("resolution") and original.review_id else None)
    return policy.decide("c", "s", "a", finding, signals, flags, resolutions).state


def metrics(rows):
    matrix = {e: {p: 0 for p in STATES} for e in STATES}
    for expected, predicted in rows:
        matrix[expected][predicted] += 1
    restricted = [(e, p) for e, p in rows if e != policy.CLEARED]
    clear = [(e, p) for e, p in rows if e == policy.CLEARED]
    tp = sum(1 for e, p in rows if e != policy.CLEARED and p != policy.CLEARED)
    fp = sum(1 for e, p in rows if e == policy.CLEARED and p != policy.CLEARED)
    fn = sum(1 for e, p in rows if e != policy.CLEARED and p == policy.CLEARED)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else None
    return {
        "n": len(rows), "accuracy": sum(e == p for e, p in rows) / len(rows),
        "restriction_precision": precision, "restriction_recall": recall, "restriction_f1": f1,
        "false_clearance_rate": fn / len(restricted) if restricted else None,
        "false_block_or_review_rate": fp / len(clear) if clear else None,
        "review_rate": sum(p == policy.REVIEW_REQUIRED for _, p in rows) / len(rows),
        "automated_coverage": sum(p != policy.REVIEW_REQUIRED for _, p in rows) / len(rows),
        "confusion_matrix_expected_by_predicted": matrix,
    }


def run(path=Path(__file__).with_name("eligibility_benchmark.json")):
    examples = json.loads(path.read_text(encoding="utf-8"))
    results = {"misclassified": []}
    for split in ("dev", "heldout"):
        rows = []
        for example in (e for e in examples if e["split"] == split):
            predicted = predict(example)
            rows.append((example["expected"], predicted))
            if predicted != example["expected"]:
                results["misclassified"].append({"id": example["id"], "family": example["family"],
                                                 "expected": example["expected"], "predicted": predicted,
                                                 "note": example["note"]})
        results[split] = metrics(rows)
    return results


if __name__ == "__main__":
    output = run()
    Path(__file__).with_name("eligibility_benchmark_results.json").write_text(
        json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(output, indent=2))
