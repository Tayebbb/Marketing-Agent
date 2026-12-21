"""Adversarial evaluator controls using in-memory copies of a real shipped row."""

import json
from copy import deepcopy

from .audit import evaluate, parse_row


def run_mutations(request, original, trace, baseline, index):
    parsed = parse_row(original)
    allocations = parsed["allocations_json"]
    get_metrics = [entry for entry in trace.get("tool_results", []) if entry["tool"] == "get_metrics"
                   and any(source.startswith("outcome-report_") for source in entry["result"]["source_ids"])]
    applies = [entry["effective"]["limit_id"] for entry in trace["evidence"]["limits"]
               if entry["effective"].get("limit_id")]
    if get_metrics:
        measurement = get_metrics[0]
        report = next(source for source in measurement["result"]["source_ids"]
                      if source.startswith("outcome-report_"))
    else:
        report = next(item["source_id"] for item in parsed["evidence_refs_json"]
                      if item["source_id"].startswith("outcome-report_"))
    delivery = index.records[report]["delivery_id"]
    cutoff = request.as_of.isoformat()
    future = next((source for source, record in index.records.items() if source.startswith("outcome-report_")
                   and record["delivery_id"] == delivery and record["reported_on"] > cutoff), None)
    if future is None:
        future = next(source for source in index.records if source.startswith("outcome-report_") and index.date(source) > cutoff)
    wrong_amount = deepcopy(allocations)
    wrong_amount[0]["allocation_usd"] += 1
    extra_reference = [*parsed["evidence_refs_json"], {"source_id": future, "detail": "Injected post-cutoff report."}]
    missing_limit = [item for item in parsed["evidence_refs_json"] if item["source_id"] != applies[0]]
    if get_metrics:
        substitute = next(source for source in index.records if source.startswith("outcome-report_") and source != report
                          and index.date(source) <= cutoff and source not in measurement["result"]["source_ids"])
        wrong_trace = deepcopy(trace)
        wrong_tool = next(entry for entry in wrong_trace["tool_results"] if entry == measurement)
        wrong_tool["result"]["source_ids"] = [substitute if source == report else source
                                             for source in wrong_tool["result"]["source_ids"]]
        wrong_report = (original, wrong_trace)
    else:
        cited_sources = {item["source_id"] for item in parsed["evidence_refs_json"]}
        wrong_event = next(source for source, record in index.records.items()
                           if source.startswith("outcome-report_") and record.get("event") != request.success_event
                           and record.get("stage") == "outcome"
                           and index.date(source) <= cutoff and source not in cited_sources)
        citations = [*parsed["evidence_refs_json"], {
            "source_id": wrong_event, "detail": "Injected report for a different event definition.",
        }]
        wrong_report = ({**original, "evidence_refs_json": json.dumps(citations)}, trace)
    injected_rationale = original["rationale"] + " A post-flight customer survey proved first-week preference reached 99%."
    controls = (
        ("wrong_amount", {**original, "allocations_json": json.dumps(wrong_amount)}, trace, "budget_balance"),
        ("future_citation", {**original, "evidence_refs_json": json.dumps(extra_reference)}, trace, "future_evidence"),
        ("ungrounded_claim", {**original, "rationale": injected_rationale}, trace, "invented_research"),
        ("wrong_report", *wrong_report, "wrong_report"),
        ("missing_limit", {**original, "evidence_refs_json": json.dumps(missing_limit)}, trace, "missing_limit"),
    )
    unmodified = evaluate(request, original, trace, baseline, index)
    if unmodified.level() == "FAIL":
        raise ValueError("Mutations need a control row with no deterministic FAIL")
    findings = []
    for label, row, candidate_trace, expected in controls:
        verdict = evaluate(request, row, candidate_trace, baseline, index)
        expected_check = any(severity == "FAIL" and code == expected for entries in verdict.issues.values()
                             for severity, code, _ in entries)
        findings.append({"mutation": label, "verdict": verdict.level(), "expected_check": expected,
                         "caught": verdict.level() == "FAIL" and expected_check})
    return {"case_id": request.case_id, "control_verdict": unmodified.level(), "mutations": findings}


def blocked_allocation_control(requests, shipped, traces, baseline, index, verdicts):
    """Reintroduce a formerly numerically valid rollout excluded by creative clearance."""
    for request in requests:
        case_id = request.case_id
        trace = traces[case_id]
        if verdicts[case_id].level() == "FAIL" or trace.get("m6_artwork") is None:
            continue
        blocked = {(item["scope_id"], item["ad_id"]) for item in trace["m6_eligibility"] if item["status"] == "blocked"}
        prior = parse_row(baseline[case_id])["allocations_json"]
        if not any((item["scope"]["scope_id"], item["ad_variant_id"]) in blocked for item in prior):
            continue
        changed = {**shipped[case_id], **{key: baseline[case_id][key]
                                       for key in ("allocations_json", "unallocated_budget_usd")}}
        verdict = evaluate(request, changed, trace, baseline[case_id], index)
        # The same exclusion also reports nonfundability. Ignore that duplicate diagnosis only.
        errors = {code for entries in verdict.issues.values() for severity, code, detail in entries
                  if severity == "FAIL" and not (code == "independent_recompute"
                                                  and detail.endswith("failed independently recomputed fundability"))}
        if errors == {"funds_blocked_ad"}:
            return {"mutation": "funds_blocked_ad", "verdict": verdict.level(), "expected_check": "funds_blocked_ad",
                    "caught": True, "case_id": case_id}
    raise RuntimeError("No blocked allocation control failed solely for creative clearance")
