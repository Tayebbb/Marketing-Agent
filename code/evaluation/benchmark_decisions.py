"""Export and run the M4 semantic benchmark from the repository root."""

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import config
from agent.llm.decisions import (
    CHECK_VERSION, EVIDENCE_INSTRUCTION, RUBRICS, Decisions, choice_outcome,
    json_text, question_for, trigger_enabled, usage_record,
)
from agent.llm.client import Responses
from agent.llm.ledger import Ledger
from evaluation.decision_fixtures import CASE_IDS, build_corpus

EVAL_DIR = Path(__file__).resolve().parent
CORPUS_PATH = EVAL_DIR / "decision_seeded_errors.jsonl"
REPORT_PATH = EVAL_DIR / "decision_benchmark.json"


def run_sol(client, example, usage_path, responses=None):
    questions = [question_for(name) for name in example["review"]["subjects"]]
    properties = {
        question["name"]: {"type": "string", "enum": [item["value"] for item in question["choices"]]}
        for question in questions
    }
    response, error, choices = None, None, {}
    start = perf_counter()
    try:
        wrapper = responses or Responses(client, usage_path, ledger=Ledger(usage_path, stop_usd=5))
        response = wrapper.create(
            example["case_id"], "decision_benchmark_sol",
            config.RESPONSES_MODEL, max_output_tokens=1500,
            instructions=EVIDENCE_INSTRUCTION,
            input=json_text({"input_json": example["review"], "questions": questions}),
            text={"format": {
                "type": "json_schema", "name": "semantic_review", "strict": True,
                "schema": {"type": "object", "properties": properties, "required": list(properties),
                           "additionalProperties": False},
            }},
        )
        choices = json.loads(response.output_text) if response.status == "completed" and response.output_text else {}
    except Exception as exc:
        error = type(exc).__name__
    call = usage_record(response, config.RESPONSES_MODEL, (perf_counter() - start) * 1000)
    call.update(service="responses", case_id=example["case_id"], purpose="decision_benchmark_sol",
                status="error" if error else "ok", error=error, cache_hit=False)
    answers = {name: {"type": "choice", "choice": choices[name]} if name in choices else {"type": "missing"}
               for name in properties}
    return answers, [call]


def summarize(results):
    by_type = {kind: Counter() for kind in RUBRICS}
    route_choices = {}
    calls = [call for result in results for call in result["calls"]]
    for result in results:
        for name, expected in result["expected_issue"].items():
            kind = name.split(".", 1)[0]
            answer = result["answers"].get(name, {})
            observed = choice_outcome(name, answer)
            count = by_type[kind]
            count["positives" if expected else "negatives"] += 1
            if observed is None:
                count["abstentions_positive" if expected else "abstentions_negative"] += 1
            elif observed:
                count["true_positives" if expected else "false_positives"] += 1
            if kind == "route":
                route_choices.setdefault(result["expected_route"], Counter())[answer.get("choice", "abstain")] += 1
    questions = {}
    for kind, count in by_type.items():
        positive, negative = count["positives"], count["negatives"]
        questions[kind] = {
            key: count[key] for key in (
                "positives", "negatives", "true_positives", "false_positives",
                "abstentions_positive", "abstentions_negative",
            )
        }
        questions[kind].update(
            recall=count["true_positives"] / positive if positive else None,
            false_positive_rate=count["false_positives"] / negative if negative else None,
            false_positive_rate_upper_bound=(count["false_positives"] + count["abstentions_negative"]) / negative
            if negative else None,
        )
    observed_calls = [call for call in calls if call["status"] == "ok" and call["cost_usd"] is not None]
    return {
        "examples": len(results), "questions": questions, "route_confusion": route_choices,
        "api_attempts": sum(not call["cache_hit"] for call in calls),
        "api_errors": sum(call["status"] == "error" for call in calls),
        "metered_calls": len(observed_calls),
        "metered_cost_usd": sum(call["cost_usd"] for call in observed_calls) if observed_calls else None,
        "median_latency_ms": median(call["latency_ms"] for call in observed_calls) if observed_calls else None,
    }


def media_summary():
    path = config.TRACE_DIR / "m4-media-benchmark" / "report.json"
    if not path.is_file():
        return {"status": "not_run"}
    report = json.loads(path.read_text(encoding="utf-8"))
    return {
        "status": "complete" if report["observed"] == report["media"] else "incomplete",
        "policy": "advisory",
        "observed_media": report["observed"], "total_media": report["media"],
        "answered": report["predicates_answered"],
        "agreement_with_responses_observation": report["agrees_with_response_observation"],
        "report": path.relative_to(config.CODE_DIR).as_posix(),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="Rebuild the corpus from M3 artifacts")
    baseline_dir = config.TRACE_DIR / "m3-baseline"
    parser.add_argument("--csv", type=Path, default=baseline_dir / "output.csv")
    parser.add_argument("--traces", type=Path, default=baseline_dir)
    args = parser.parse_args(argv)
    if args.build:
        corpus = list(build_corpus(args.csv, args.traces))
        CORPUS_PATH.write_text("".join(json_text(example) + "\n" for example in corpus), encoding="utf-8", newline="\n")
    else:
        corpus = [json.loads(line) for line in CORPUS_PATH.read_text(encoding="utf-8").splitlines()]

    counts = {
        category: dict(Counter("seeded_errors" if example["corrupted"] else "controls"
                               for example in corpus if example["category"] == category))
        for category in CASE_IDS
    }
    report = {
        "check_version": CHECK_VERSION, "corpus_sha256": hashlib.sha256(CORPUS_PATH.read_bytes()).hexdigest(),
        "counts": counts, "examples": len(corpus),
        "head_to_head_examples": sum(example["head_to_head"] for example in corpus),
        "status": "blocked", "blocker": "OPENAI_API_KEY is absent from the process environment",
        "visual": media_summary(),
    }
    luna, sol, luna_subset = [], [], []
    if os.environ.get("OPENAI_API_KEY", "").strip():
        from openai import OpenAI

        run_dir = config.TRACE_DIR / f"decision-benchmark-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}"
        usage_path = run_dir / "usage.jsonl"
        with OpenAI(max_retries=0, timeout=45) as client:
            ledger = Ledger(usage_path, stop_usd=5)
            responses = Responses(client, usage_path, ledger=ledger)
            decisions = Decisions(client, usage_path, run_dir / "cache", ledger=ledger)
            for example in corpus:
                metadata = {key: example[key] for key in
                            ("example_id", "case_id", "category", "expected_issue", "expected_route")}
                answers, calls = decisions.evaluate(example["case_id"], example["review"])
                record = {**metadata, "answers": answers, "calls": calls}
                luna.append(record)
                if example["head_to_head"]:
                    luna_subset.append(record)
                    answers, calls = run_sol(client, example, usage_path, responses)
                    sol.append({**metadata, "answers": answers, "calls": calls})
                errors = [call["error"] for result in [luna[-1], *sol[-1:]] for call in result["calls"]]
                if {"AuthenticationError", "PermissionDeniedError", "NotFoundError"}.intersection(errors):
                    break
        report["status"] = "complete" if len(luna) == len(corpus) and all(
            any(call["status"] in ("ok", "cache_hit") and call["cost_usd"] is not None for call in item["calls"])
            for item in luna
        ) else "incomplete"
        report["blocker"] = None if report["status"] == "complete" else "One or more Luna requests were unmetered or failed."
        report["usage_log"] = usage_path.relative_to(config.CODE_DIR).as_posix()

    report["models"] = {config.DECISIONS_MODEL: summarize(luna)}
    report["head_to_head"] = {config.DECISIONS_MODEL: summarize(luna_subset), config.RESPONSES_MODEL: summarize(sol)}
    report["triggers_enabled"] = {kind: trigger_enabled(report, kind) for kind in RUBRICS}
    report["results"] = {config.DECISIONS_MODEL: luna, config.RESPONSES_MODEL: sol}
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{report['status']}: {len(luna)}/{len(corpus)} Luna examples, {len(sol)}/{report['head_to_head_examples']} Sol examples")
    if report["blocker"]:
        print(report["blocker"])
    return int(report["status"] != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
