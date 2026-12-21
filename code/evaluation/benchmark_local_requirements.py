"""Compare deterministic eligibility with a local Ollama extraction ablation."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import policy, requirements
from agent.llm.ollama import Ollama
from evaluation.eligibility_benchmark import metrics, predict


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="qwen2.5:0.5b")
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("eligibility_local_results.json"))
    args = parser.parse_args(argv)
    client = Ollama(args.model)
    client.require_model()
    examples = json.loads(Path(__file__).with_name("eligibility_benchmark.json").read_text(encoding="utf-8"))
    result = {"model": args.model, "provider": "Ollama local", "cost_usd": 0.0, "api_calls": 0,
              "errors": [], "splits": {}, "predictions": []}
    for split in ("dev", "heldout"):
        deterministic, assisted = [], []
        for item in (entry for entry in examples if entry["split"] == split):
            deterministic_state = predict(item)
            deterministic.append((item["expected"], deterministic_state))
            extracted = ()
            if item["note"]:
                result["api_calls"] += 1
                try:
                    extracted, rejected = requirements.extract(
                        client, item["id"], item["note"], authority="unknown",
                    )
                    result.setdefault("rejected", []).extend(
                        {"id": item["id"], **entry} for entry in rejected
                    )
                    result["usage"] = result.get("usage", [])
                    result["usage"].append(client.last_usage)
                except RuntimeError as exc:
                    result["errors"].append({"id": item["id"], "error": str(exc)})
            flags = requirements.model_flags(extracted)
            assisted_state = predict(item, flags)
            assisted.append((item["expected"], assisted_state))
            result["predictions"].append({
                "id": item["id"], "expected": item["expected"], "deterministic": deterministic_state,
                "deterministic_plus_local_model": assisted_state,
            })
        result["splits"][split] = {
            "deterministic": metrics(deterministic),
            "deterministic_plus_local_model": metrics(assisted),
            "changes": sum(before[1] != after[1] for before, after in zip(deterministic, assisted)),
            "reviewed_by_model": sum(state == policy.REVIEW_REQUIRED for _, state in assisted),
        }
    result["usage_summary"] = {
        "calls": len(result.get("usage", [])),
        "prompt_tokens": sum(item.get("prompt_tokens") or 0 for item in result.get("usage", [])),
        "output_tokens": sum(item.get("output_tokens") or 0 for item in result.get("usage", [])),
        "latency_ms": sum(item.get("latency_ms") or 0 for item in result.get("usage", [])),
        "estimated_cost_usd": 0.0,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "usage"}, indent=2, ensure_ascii=False))
    return int(bool(result["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
