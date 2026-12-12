import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from agent import config
from agent.coverage import build_coverage
from agent.db import Database, read_requests
from agent.evidence import EvidenceStore
from agent.orchestrator import build_plan
from agent.serialize import output_row, write_csv
from agent.trace import write_case_trace


def safe_id(text: str) -> str:
    if not text or not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in text):
        raise argparse.ArgumentTypeError(f"Invalid identifier {text!r}")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build campaign allocation plans.")
    parser.add_argument("--input", type=Path, default=config.DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=config.DEFAULT_OUTPUT)
    parser.add_argument("--cases", nargs="+", metavar="CASE_ID",
                        help="Space- or comma-separated case IDs")
    parser.add_argument("--no-llm", action="store_true",
                        help="Use the deterministic M3 baseline")
    parser.add_argument("--mode", choices=("baseline", "agent"), help="Use baseline or agent mode (default agent)")
    parser.add_argument("--model", choices=(config.RESPONSES_MODEL, config.ESCALATION_MODEL), default=config.RESPONSES_MODEL)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--budget-usd", type=float, default=150)
    parser.add_argument("--no-vision", action="store_true")
    parser.add_argument("--run-id", type=safe_id,
                        default=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    parser.add_argument("--constraint-coverage", action="store_true",
                        help="Audit question and limit-note templates and write a JSON report")
    args = parser.parse_args(argv)
    if args.concurrency < 1 or not 0 < args.budget_usd <= 150:
        parser.error("Concurrency must be positive and the per-run budget must be in (0, 150].")
    if args.no_llm and args.mode == "agent":
        parser.error("--no-llm cannot be used with --mode agent")
    mode = args.mode or ("baseline" if args.no_llm else "agent")
    if args.output.resolve().is_relative_to(config.DATASET.resolve()):
        parser.error("Output must be outside the supplied dataset")
    if args.output.resolve() == args.input.resolve():
        parser.error("Output cannot overwrite the request input")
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
    if mode == "agent":
        from agent.llm.run import run_agent

        for request in requests:
            safe_id(request.case_id)
        return run_agent(requests, store, config.TRACE_DIR / args.run_id, args.output,
                         model=args.model, concurrency=args.concurrency, budget=args.budget_usd,
                         inspect_media=not args.no_vision)
    rows = []
    failed = []
    initial_failures = 0
    independent_passes = 0
    a1_cases = 0
    ties = 0
    for request in requests:
        safe_id(request.case_id)
        plan, trace = build_plan(request, store)
        a1_cases += "A1" in trace["assumptions"]
        ties += trace["a2_same_date_tie_count"]
        initial_failures += not trace["initial_verifier"].ok
        independent_passes += trace["independent_verifier"].ok
        if not trace["verifier"].ok or not trace["independent_verifier"].ok:
            failed.append(request.case_id)
        else:
            rows.append(output_row(request, plan))
            trace["tool_calls"].append("output_row")
        write_case_trace(config.TRACE_DIR / args.run_id, request.case_id, trace)
    if failed:
        parser.exit(1, f"Verification failed after fallback for {', '.join(failed)}. See case traces.\n")
    write_csv(args.output, rows)
    print(f"Wrote {len(rows)} cases to {args.output} in {perf_counter() - started:.3f}s")
    print(f"Initial verifier passes: {len(rows) - initial_failures}/{len(rows)}. "
          f"Independent verifier passes: {independent_passes}/{len(rows)}. "
          f"A1 cases: {a1_cases}. A2 visible same-date ties: {ties}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
