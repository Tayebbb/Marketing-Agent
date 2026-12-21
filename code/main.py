import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from agent import config
from agent.coverage import build_coverage
from agent.db import Database, read_requests
from agent.evidence import EvidenceStore
from agent.orchestrator import build_plan
from agent.serialize import output_row, write_csv
from agent.trace import write_case_trace, write_trace_manifest


def safe_id(text: str) -> str:
    if not text or not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in text):
        raise argparse.ArgumentTypeError(f"Invalid identifier {text!r}")
    return text


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "review":
        from agent.review import cli
        return cli(argv[1:])
    parser = argparse.ArgumentParser(description="Build campaign allocation plans.")
    parser.add_argument("--input", type=Path, default=config.DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=config.DEFAULT_OUTPUT)
    parser.add_argument("--cases", nargs="+", metavar="CASE_ID",
                        help="Space- or comma-separated case IDs")
    parser.add_argument("--no-llm", action="store_true",
                        help="Use the deterministic M3 baseline")
    parser.add_argument("--mode", choices=("baseline", "agent"), help="Use baseline or agent mode (default agent)")
    parser.add_argument("--model", choices=(config.RESPONSES_MODEL, config.ESCALATION_MODEL), default=config.RESPONSES_MODEL)
    parser.add_argument("--local-requirements", action="store_true",
                        help="Use a local Ollama model only to flag requirement evidence for human review")
    parser.add_argument("--ollama-model", default="qwen2.5:0.5b",
                        help="Installed local Ollama model for --local-requirements")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--budget-usd", type=float, default=5)
    parser.add_argument("--no-vision", action="store_true")
    replay = parser.add_mutually_exclusive_group()
    replay.add_argument("--from-traces", type=Path, help="Rebuild the verified CSV from the final trace manifest")
    replay.add_argument("--repair-from-traces", type=Path, help="Apply M6 eligibility to saved M4 case traces offline")
    parser.add_argument("--run-id", type=safe_id,
                        default=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    parser.add_argument("--constraint-coverage", action="store_true",
                        help="Audit question and limit-note templates and write a JSON report")
    args = parser.parse_args(argv)
    if args.concurrency < 1 or not 0 < args.budget_usd <= 5:
        parser.error("Concurrency must be positive and the live M6 budget must be in (0, 5].")
    if args.no_llm and args.mode == "agent":
        parser.error("--no-llm cannot be used with --mode agent")
    mode = args.mode or ("baseline" if args.no_llm or args.local_requirements else "agent")
    if args.local_requirements and mode == "agent":
        parser.error("--local-requirements runs with baseline mode; it does not replace the live Responses agent.")
    if args.output.resolve().is_relative_to(config.DATASET.resolve()):
        parser.error("Output must be outside the supplied dataset")
    if args.output.resolve() == args.input.resolve():
        parser.error("Output cannot overwrite the request input")
    if args.from_traces:
        from agent.replay import from_traces
        from_traces(args.from_traces, args.output)
        return 0
    started = perf_counter()
    requests = read_requests(args.input)
    ids = {request.case_id for request in requests}
    if len(ids) != len(requests):
        parser.error("Input contains duplicate case IDs")
    if args.cases:
        selected = {case for group in args.cases for case in group.split(",")}
        if unknown := selected - ids:
            parser.error(f"Unknown case IDs: {', '.join(sorted(unknown))}")
        requests = [request for request in requests if request.case_id in selected]
    if args.local_requirements and len(requests) > 25:
        parser.error("--local-requirements is bounded to 25 cases per invocation; select cases with --cases.")

    database = Database(config.DATASET)
    if args.constraint_coverage:
        report = build_coverage(requests, database.rows("ad_limits"))
        path = args.output if args.output != config.DEFAULT_OUTPUT else (
            config.TRACE_DIR / args.run_id / "constraint_coverage.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        print(f"Coverage: {report['request_count']} requests, {report['limit_note_count']} limit notes, "
              f"{report['unparsed_rule_like_count']} unparsed rule-like items. Report: {path}")
        return int(report["unparsed_rule_like_count"] > 0)

    store = EvidenceStore(database)
    if args.repair_from_traces:
        from agent.replay import replay_saved
        target = config.TRACE_DIR / args.run_id
        if target.resolve() == args.repair_from_traces.resolve():
            parser.error("The repaired trace directory must differ from the preserved source")
        replay_saved(requests, store, args.repair_from_traces, target, args.output)
        return 0
    if mode == "agent":
        from agent.llm.run import run_agent

        for request in requests:
            safe_id(request.case_id)
        if len(requests) > 25:
            parser.error("Live M6 mode accepts up to 25 explicitly selected cases. Use --repair-from-traces for the full set.")
        return run_agent(requests, store, config.TRACE_DIR / args.run_id, args.output,
                         model=args.model, concurrency=args.concurrency, budget=args.budget_usd,
                         inspect_media=not args.no_vision)
    rows = []
    requirement_extractor = None
    if args.local_requirements:
        from agent.llm.ollama import Ollama
        requirement_extractor = Ollama(args.ollama_model)
        requirement_extractor.require_model()
    failed = []
    initial_failures = 0
    independent_passes = 0
    a1_cases = 0
    ties = 0
    for request in requests:
        safe_id(request.case_id)
        plan, trace = build_plan(
            request, store, artwork=[] if requirement_extractor is not None else None,
            requirement_extractor=requirement_extractor,
        )
        a1_cases += "A1" in trace["assumptions"]
        ties += trace["a2_same_date_tie_count"]
        initial_failures += not trace["initial_verifier"].ok
        independent_passes += trace["independent_verifier"].ok
        if not trace["verifier"].ok or not trace["independent_verifier"].ok:
            failed.append(request.case_id)
        else:
            row = output_row(request, plan)
            rows.append(row)
            trace["final_row"] = list(row)
            trace["tool_calls"].append("output_row")
        write_case_trace(config.TRACE_DIR / args.run_id, request.case_id, trace)
    if failed:
        parser.exit(1, f"Verification failed after fallback for {', '.join(failed)}. See case traces.\n")
    write_csv(args.output, rows)
    write_trace_manifest(config.TRACE_DIR / args.run_id, [request.case_id for request in requests], args.output)
    print(f"Wrote {len(rows)} cases to {args.output} in {perf_counter() - started:.3f}s")
    print(f"Initial verifier passes: {len(rows) - initial_failures}/{len(rows)}. "
          f"Independent verifier passes: {independent_passes}/{len(rows)}. "
          f"A1 cases: {a1_cases}. A2 visible same-date ties: {ties}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
