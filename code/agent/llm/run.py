"""Run and checkpoint Responses cases concurrently."""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import config
from ..orchestrator import build_plan
from ..replay import finalize_case
from ..serialize import output_row, write_csv
from ..trace import write_case_trace, write_trace_manifest
from .client import Responses
from .decisions import Decisions, json_text
from .loop import run_case
from .tools import load_briefs
from .vision import Vision


def final_row(record):
    row = list(record["row"])
    if record["fallback"]:
        return row
    preceding, separator, missing = row[-1].rpartition(" Information to confirm: ")
    if separator:
        items = [item.strip().rstrip(".") for item in missing.split("; ") if item.strip().rstrip(".")]
        sentences = " ".join(item[0].upper() + item[1:] + "." for item in items)
        row[-1] = f"{preceding} {sentences}".rstrip()
    return row


def run_agent(requests, store, directory, output, *, model, concurrency, budget, inspect_media=True):
    from openai import OpenAI

    if not os.environ.get("OPENAI_API_KEY", "").strip():
        raise ValueError("Set OPENAI_API_KEY in the environment for agent mode.")
    directory.mkdir(parents=True, exist_ok=True)
    calibration_path = config.CODE_DIR / "evaluation" / "decision_benchmark.json"
    calibration = json.loads(calibration_path.read_text(encoding="utf-8")) if calibration_path.is_file() else {}
    implementation = hashlib.sha256()
    for filename in ("client.py", "decisions.py", "loop.py", "tools.py", "vision.py"):
        implementation.update(Path(__file__).with_name(filename).read_bytes())
    for filename in ("eligibility.py", "orchestrator.py", "replay.py", "reviewed_media.json", "verify.py", "verify_independent.py"):
        implementation.update((Path(__file__).resolve().parents[1] / filename).read_bytes())
    version = implementation.hexdigest()
    briefs = load_briefs(store.directory / "campaign_briefs")
    checkpoints = directory / "checkpoints"
    checkpoints.mkdir(exist_ok=True)
    with OpenAI(max_retries=0, timeout=45) as client:
        responses = Responses(client, directory / "usage.jsonl", stop_usd=budget, warn_usd=min(100, budget * 0.8))
        decisions = Decisions(client, directory / "usage.jsonl", config.TRACE_DIR / "decision-cache",
                              ledger=responses.ledger)
        vision = Vision(responses, store.directory, config.TRACE_DIR / "vision-cache") if inspect_media else None

        def execute(request):
            key = hashlib.sha256(json_text([request, model, inspect_media, version, calibration.get("triggers_enabled")])
                                 .encode()).hexdigest()
            checkpoint = checkpoints / f"{request.case_id}.json"
            if checkpoint.is_file():
                existing = json.loads(checkpoint.read_text(encoding="utf-8"))
                if existing["key"] == key:
                    return existing
            baseline, trace = build_plan(request, store)
            plan = run_case(request, store, baseline, trace, responses, decisions, briefs, calibration,
                            model=model, vision=vision)
            row, trace = finalize_case(request, store, final_row({
                "row": output_row(request, plan), "fallback": trace["used_baseline"],
            }), trace)
            record = {
                "key": key, "row": row, "fallback": trace["used_baseline"],
                "verifier_pass": trace["verifier"].ok and trace["independent_verifier"].ok,
                "escalated": len(set(trace["agent_models"])) > 1, "disagreements": len(trace["disagreements"]),
                "verified_test_inputs": len(trace["verified_test_inputs"]),
            }
            write_case_trace(directory, request.case_id, trace)
            if "budget_ceiling" not in trace["agent_errors"]:
                temporary = checkpoint.with_suffix(".tmp")
                temporary.write_text(json_text(record), encoding="utf-8")
                temporary.replace(checkpoint)
            return record

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            results = list(pool.map(execute, requests))
    if not all(record["verifier_pass"] for record in results):
        raise RuntimeError("One or more agent and fallback rows failed a deterministic verifier")
    write_csv(output, (record["row"] for record in results))
    write_trace_manifest(directory, [request.case_id for request in requests], output)
    summary = {"cases": len(results), **{key: sum(record[key] for record in results)
               for key in ("fallback", "verifier_pass", "escalated", "disagreements", "verified_test_inputs")}}
    usage_path = directory / "usage.jsonl"
    if usage_path.is_file():
        by_group = {}
        for line in usage_path.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            group = by_group.setdefault(f"{item['model']}/{item['purpose']}", {})
            for field in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "cost_usd",
                          "latency_ms"):
                group[field] = group.get(field, 0) + (item.get(field) or 0)
            group["calls"] = group.get("calls", 0) + (not item.get("cache_hit", False))
            group["cache_hits"] = group.get("cache_hits", 0) + bool(item.get("cache_hit"))
        summary["usage"] = by_group
    (directory / "summary.json").write_text(json_text(summary) + "\n", encoding="utf-8")
    print(json_text(summary), flush=True)
    return 0
