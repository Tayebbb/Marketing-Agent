"""Evaluate a saved run with no API calls unless explicitly requested."""

import argparse
import json
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.db import read_requests
from evaluation.audit import EvidenceIndex, evaluate, load_json, metric_pair, parse_row, read_csv, tool_payloads
from evaluation.mutations import blocked_allocation_control, run_mutations
from evaluation.reports import allocation_diffs, allocation_report, delta_counts, delta_rows, evaluation_report, usage_report
from evaluation.semantic import LIMIT, apply_semantic, fill_gaps, final_draft, gap_review, reusable_answers

CODE = Path(__file__).resolve().parents[1]
ROOT = CODE.parent
EVAL = CODE / "evaluation"


def read_traces(path, ids):
    return {case_id: load_json(path / f"{case_id}.json") for case_id in ids}


def sample_audit(dataset, traces, index):
    learned, worked = (read_csv(path) for path in
                       (traces / "m4-model-benchmark" / "sol.csv", dataset / "sample_output.csv"))
    requests = read_requests(dataset / "sample_marketing_requests.csv")
    sample_dir = traces / "m4-benchmark-sol"
    baseline = read_csv(dataset / "sample_output.csv")
    matches, expected, verified, allocations = 0, 0, 0, 0
    sample_verdicts = Counter()
    for req in requests:
        identifier = req.case_id
        actual, ideal = parse_row(learned[identifier]), parse_row(worked[identifier])
        alloc = lambda row: {metric_pair(item): item["allocation_usd"] for item in row["allocations_json"]}
        if alloc(actual) == alloc(ideal) and Decimal(actual["unallocated_budget_usd"]) == Decimal(ideal["unallocated_budget_usd"]):
            allocations += 1
        actual_metrics = {metric_pair(item): item for item in actual["decision_metrics_json"]}
        for item in ideal["decision_metrics_json"]:
            pair = metric_pair(item)
            got = actual_metrics.get(pair, {})
            for key in ("primary", "secondary"):
                expected += 1
                left, right = got.get(key, {}), item[key]
                value = left.get("value")
                if all(left.get(field) == val for field, val in right.items() if field != "value") and (
                    value == right["value"] if None in (value, right["value"]) else
                    abs(Decimal(str(value)) - Decimal(str(right["value"]))) <= Decimal("0.01")
                ):
                    matches += 1
        trace = load_json(sample_dir / f"{identifier}.json")
        # The worked sample may omit legitimate extra baseline refs. Read the frozen M3 sample trace.
        frozen = traces / "m3-samples" / f"{identifier}.json"
        base = dict(baseline[identifier])
        if frozen.is_file():
            base["evidence_refs_json"] = json.dumps(load_json(frozen)["evidence"]["refs"])
        verdict = evaluate(req, learned[identifier], trace, base, index)
        verified += verdict.level("Decision") != "FAIL"
        sample_verdicts[verdict.level()] += 1
    return {"cases": len(requests), "matched_allocations": allocations, "matched_metrics": matches,
            "expected_metrics": expected, "verified": verified, "verdicts": dict(sample_verdicts)}


def diagnose_fallbacks(traces):
    notes = {
        "case_52": ("The draft used signed clearance notes as creative-copy citations. Its asset inspection identified the signed "
                    "top-76% crop and the draft explained the overlap between panel and QR receipts. The shipped M3 row "
                    "omits the required crop and does not reconcile the pooled dashboard result. A policy-aware fix needs "
                    "separate copy and clearance citations."),
        "case_100": ("The draft cited catalog ad_128 for a detail in the opening shot. The exact-reference check rejected it "
                     "twice. The funded markets stayed intact. The shipped copy-order idea misses the explicit first-flavor-shot "
                     "test. A fix needs a served image or timestamped visual reference and a single flavor-shot variable."),
        "case_305": ("The draft cited ad_213 for on-screen text, but that headline is absent from the catalog caption. The "
                     "saved frame inspection supports the headline and distinguishes the demonstration-only tilt image. "
                     "The shipped row funds the asset identified by the notes but gives no served-artwork rationale or "
                     "clearance-preserving visual edit. A fix needs a typed artwork citation."),
    }
    result = {}
    for case_id, trace in traces.items():
        if trace.get("used_baseline"):
            errors = " / ".join(dict.fromkeys(trace.get("agent_errors", []))) or "Unspecified"
            result[case_id] = f"{notes.get(case_id, 'The agent exhausted repair and shipped M3.')} Logged errors: {errors}."
    return result


def is_gap(verdict, row):
    signals = {code for entries in verdict.issues.values() for _, code, _ in entries}
    return bool(signals & {"baseline_fallback", "media_not_inspected", "visual_reference_is_copy",
                           "causal_overclaim", "test_controls", "missing_test", "unreconciled_rationale_number",
                           "omitted_signed_crop"} or row["creative_recommendations_json"] or row["comparisons_json"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "dataset")
    parser.add_argument("--output", type=Path, default=ROOT / "output.csv")
    final = CODE / "traces" / "m6-final"
    parser.add_argument("--traces", type=Path, default=final if (final / "manifest.json").is_file()
                        else CODE / "traces" / "m4-scored")
    parser.add_argument("--baseline", type=Path, default=CODE / "traces" / "m3-baseline" / "output.csv")
    parser.add_argument("--reports", type=Path, default=EVAL)
    parser.add_argument("--semantic-gaps", action="store_true")
    parser.add_argument("--semantic-limit", type=int, choices=range(LIMIT + 1), default=LIMIT, metavar="0..60")
    args = parser.parse_args(argv)
    if args.reports.resolve().is_relative_to(args.dataset.resolve()):
        parser.error("Reports must be written outside the supplied dataset")
    requests = read_requests(args.dataset / "marketing_requests.csv")
    ids = [req.case_id for req in requests]
    after, before = read_csv(args.output), read_csv(args.baseline)
    if len(ids) != len(set(ids)) or set(ids) != after.keys() or set(ids) != before.keys():
        parser.error("Scored input, M3 and the final run must cover the same unique case IDs")
    try:
        traces = read_traces(args.traces, ids)
    except FileNotFoundError as exc:
        parser.error(f"Missing scored trace {exc.filename}")
    index = EvidenceIndex(args.dataset)
    calibration = load_json(EVAL / "decision_benchmark.json")
    verdicts, cached, eligible = {}, {}, []
    cache_dir = args.traces.parent / "decision-cache"
    for req in requests:
        identifier = req.case_id
        verdict = evaluate(req, after[identifier], traces[identifier], before[identifier], index)
        verdicts[identifier] = verdict
        row = parse_row(after[identifier])
        checkpoint = args.traces / "checkpoints" / f"{identifier}.json"
        cached[identifier] = reusable_answers(
            traces[identifier], row, load_json(checkpoint) if checkpoint.is_file() else None, cache_dir,
        )
        if not cached[identifier][0] and is_gap(verdict, row):
            eligible.append((identifier, gap_review(row, tool_payloads(traces[identifier]))))
    fills = {}
    gap_log = args.traces.parent / "m5-semantic-gaps" / "usage.jsonl"
    usage_lines = gap_log.read_text(encoding="utf-8").splitlines() if args.semantic_gaps and gap_log.is_file() else []
    if args.semantic_gaps:
        fills = fill_gaps(eligible, gap_log, gap_log.parent / "cache", limit=args.semantic_limit)
    added_lines = (gap_log.read_text(encoding="utf-8").splitlines()[len(usage_lines):]
                   if args.semantic_gaps and gap_log.is_file() else [])
    new_calls = sum(not json.loads(line).get("cache_hit") for line in added_lines)
    for identifier, verdict in verdicts.items():
        answers, origin = cached[identifier]
        if identifier in fills:
            answers, origin = fills[identifier], "M5 semantic gap"
        apply_semantic(verdict, answers, origin, calibration)
    seed = next(req for req in requests if verdicts[req.case_id].level() != "FAIL"
                and parse_row(after[req.case_id])["allocations_json"]
                and any(item["effective"].get("limit_id") for item in traces[req.case_id]["evidence"]["limits"])
                and (
                    any(name == "get_metrics" and any(source.startswith("outcome-report_") for source in result["source_ids"])
                        for name, _, result in tool_payloads(traces[req.case_id]))
                    or any(item["source_id"].startswith("outcome-report_")
                           for item in parse_row(after[req.case_id])["evidence_refs_json"])
                ))
    mutations = run_mutations(seed, after[seed.case_id], traces[seed.case_id], before[seed.case_id], index)
    if (args.traces / "m6_run.json").is_file():
        mutations["mutations"].append(blocked_allocation_control(requests, after, traces, before, index, verdicts))
    if not all(item["caught"] for item in mutations["mutations"]):
        raise RuntimeError("A seeded defect escaped its intended evaluator check")
    delta = delta_rows(before, after, traces, verdicts)
    falls = diagnose_fallbacks(traces)
    samples = sample_audit(args.dataset, CODE / "traces", index)
    stats = {
        "new_calls": new_calls, "eligible_semantic_gaps": len(eligible),
        "matched_semantic_cases": sum(bool(item[0]) for item in cached.values()),
        "semantic_answers": sum(len(item[0]) for item in cached.values()),
        "a1_cases": sum(bool(v.stats.get("a1_scopes")) for v in verdicts.values()),
        "a1_funded_cases": sum(bool(v.stats.get("a1_cents")) for v in verdicts.values()),
        "a1_scopes": sum(v.stats.get("a1_scopes", 0) for v in verdicts.values()),
        "a1_cents": sum(v.stats.get("a1_cents", 0) for v in verdicts.values()),
        "metric_pairs": sum(v.stats.get("metric_pairs", 0) for v in verdicts.values()),
        "retrieved_pairs": sum(v.stats.get("retrieved_pairs", 0) for v in verdicts.values()),
        "citations": sum(v.stats.get("citations", 0) for v in verdicts.values()),
        "direct_citations": sum(v.stats.get("direct", 0) for v in verdicts.values()),
        "inherited_citations": sum(v.stats.get("baseline_only", 0) for v in verdicts.values()),
        "media_cases": sum(bool(v.stats.get("media_ads", 0)) for v in verdicts.values()),
        "evidence_coverage": {
            key: sum(len(v.stats.get("evidence_coverage", {}).get(key, [])) for v in verdicts.values())
            for key in ("expected", "retrieved", "confirmed", "pending", "unavailable", "excluded",
                        "missing_mandatory")
        },
    }
    summary = {
        "overall": dict(Counter(item.level() for item in verdicts.values())),
        "axes": {axis: dict(Counter(item.level(axis) for item in verdicts.values()))
                 for axis in ("Evidence", "Reasoning", "Decision")},
        "issues": dict(Counter(code for item in verdicts.values() for entries in item.issues.values()
                               for _, code, _ in entries)),
        "fails": {identifier: [code for entries in v.issues.values() for severity, code, _ in entries if severity == "FAIL"]
                  for identifier, v in verdicts.items() if v.level() == "FAIL"},
        "delta": delta_counts(delta), "sample": samples, "fallbacks": falls, "coverage": stats,
        "mutations": mutations,
        "a1": {identifier: {key: item.stats[key] for key in ("a1_scopes", "a1_cents", "a1_pairs")}
               for identifier, item in verdicts.items() if item.stats.get("a1_scopes")},
    }
    changes = args.traces / "allocation_changes.json"
    prior_path = args.traces.parent / "m5-baseline" / "summary.json"
    prior = load_json(prior_path) if changes.is_file() and prior_path.is_file() else None
    m6_baseline = args.traces.parent / "m6-baseline"
    prior_m6 = load_json(m6_baseline / "summary.json") if changes.is_file() and m6_baseline.is_dir() else None
    replay_run = load_json(args.traces / "m6_run.json") if (args.traces / "m6_run.json").is_file() else {}
    final_stage = replay_run.get("stage") or ("M6.1" if prior_m6 else "M6")
    usage, costs = usage_report(args.traces, traces, final_stage=final_stage)
    summary["costs"] = costs
    args.reports.mkdir(parents=True, exist_ok=True)
    (args.reports / "evaluation.md").write_text(
        evaluation_report(verdicts, summary["delta"], falls, samples, stats, mutations,
                          prior=prior, prior_m6=prior_m6, final_stage=final_stage),
        encoding="utf-8", newline="\n",
    )
    (args.reports / "usage_report.md").write_text(usage, encoding="utf-8", newline="\n")
    if changes.is_file():
        detail = allocation_report(load_json(changes))
        if prior_m6:
            frozen = read_csv(m6_baseline / "reference.csv")
            if frozen.keys() != after.keys():
                parser.error("The frozen M6 output must cover the same case IDs")
            final_changes = allocation_diffs(frozen, after, traces)
            summary["allocation_changes_from_m6"] = [item["case_id"] for item in final_changes]
            detail = allocation_report(final_changes, "M6", final_stage) + "\n" + allocation_report(
                load_json(changes), "M5", final_stage, heading="##")
        (args.reports / "allocation_changes.md").write_text(detail, encoding="utf-8", newline="\n")
    audit_dir = args.traces.parent / ("m6-evaluation" if changes.is_file() else "m5-evaluation")
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                            encoding="utf-8", newline="\n")
    (audit_dir / "case_deltas.jsonl").write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in delta), encoding="utf-8", newline="\n",
    )
    print(json.dumps({key: value for key, value in summary.items() if key not in ("a1", "fails")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
