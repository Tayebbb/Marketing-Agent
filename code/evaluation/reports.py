"""Summarize evaluation changes and reconcile the saved API usage ledgers."""

import json
import re
from collections import Counter, defaultdict
from decimal import Decimal
from statistics import median

from agent.config import DECISIONS_CACHE_WRITE_PRICE, DECISIONS_MODEL, MODEL_TOKEN_PRICES, RESPONSE_CACHE_WRITE_PRICES

from .audit import AXES, parse_row
from .semantic import final_draft

MISSING = re.compile(r"\b(?:missing|unavailable|not available|not found|still needed|could not|cannot|would change|can change)\b", re.I)
GENERIC = re.compile(r"\b(?:no (?:exact|visible|approved|test-specific|quoted)|quote|price|test approval)\b", re.I)


def proposals(row):
    return [item for item in row["comparisons_json"] if item["status"] == "proposed"]


def trials(row):
    return {item["comparison_id"] for item in row["comparisons_json"] if item["status"] == "analyzed"}


def structure(item):
    return tuple(len(re.findall(r"\b" + word + r"\b", " ".join(item.get("held_fixed", [])).lower())) > 0
                 for word in ("audience", "placement", "offer", "destination", "cta"))


def delta_rows(before, after, traces, verdicts):
    entries = []
    for case_id, after_raw in after.items():
        before_raw = before[case_id]
        old, new = parse_row(before_raw), parse_row(after_raw)
        trace, verdict = traces[case_id], verdicts[case_id]
        changes = [key for key in after_raw if old[key] != new[key]]
        old_proposals, new_proposals = proposals(old), proposals(new)
        new_trials = sorted(trials(new) - trials(old))
        inspected = {entry["arguments"].get("comparison_id") for entry in trace.get("tool_results", [])
                     if entry["tool"] == "get_comparison" and "data" in entry["result"]}
        inspected_trials = sorted(set(new_trials) & inspected)
        returned = {identifier for entry in trace.get("tool_results", [])
                    for identifier in entry["result"].get("source_ids", [])}
        new_creatives = [item for item in new["creative_recommendations_json"]
                         if item not in old["creative_recommendations_json"]]
        new_anchors = {(item.get("source_id"), item.get("reference")) for item in new_creatives
                       if item.get("source_id") in returned} - {
                           (item.get("source_id"), item.get("reference")) for item in old["creative_recommendations_json"]
                       }
        draft = final_draft(trace) if not trace.get("used_baseline") else {}
        gaps = [gap for gap in draft.get("missing_information", []) if gap.strip().rstrip(".")
                and gap.strip().rstrip(".").casefold() in new["rationale"].casefold()
                and gap.strip().rstrip(".").casefold() not in old["rationale"].casefold()]
        specific = [gap for gap in gaps if not GENERIC.search(gap) and len(gap.split()) >= 5]
        issues = {code for axis in AXES for _, code, _ in verdict.issues[axis]}
        entries.append({
            "case_id": case_id, "changed_fields": changes, "identical": not changes,
            "narrative_only": bool(changes) and set(changes) <= {"rationale", "evidence_refs_json"},
            "rationale_only": changes == ["rationale"],
            "allocations_changed": "allocations_json" in changes,
            "allocation_change_verdict": verdict.level("Decision") if "allocations_json" in changes else None,
            "creative_changed": "creative_recommendations_json" in changes, "creative_new_anchors": len(new_anchors),
            "creative_anchor_review": "visual_reference_is_copy" in issues,
            "new_trials": new_trials, "retrieved_new_trials": inspected_trials,
            "proposals_changed": old_proposals != new_proposals,
            "more_named_test_controls": bool(old_proposals and new_proposals and
                                              sum(structure(new_proposals[0])) > sum(structure(old_proposals[0]))),
            "test_inputs_filled": sorted({key for item in new_proposals for key in (
                "estimated_cost_usd", "start_date", "delivery_days", "review_days", "result_date",
            ) if key in item and not any(key in prior for prior in old_proposals)}),
            "unpriced": bool(new_proposals and any("estimated_cost_usd" not in item for item in new_proposals)),
            "missing_information_reported": len(gaps), "specific_missing_information": specific,
        })
    return entries


def delta_counts(entries):
    keys = ("identical", "narrative_only", "rationale_only", "allocations_changed", "creative_changed",
            "creative_new_anchors", "creative_anchor_review", "new_trials", "retrieved_new_trials",
            "proposals_changed", "more_named_test_controls", "test_inputs_filled", "unpriced",
            "missing_information_reported", "specific_missing_information")
    return {key: sum(bool(entry[key]) for entry in entries) for key in keys}


def usd(amount):
    return f"${amount:,.2f}"


def allocation_diffs(reference, shipped, traces):
    keys = ("allocations_json", "unallocated_budget_usd")
    changes = []
    for case_id, final_row in shipped.items():
        before, after = parse_row(reference[case_id]), parse_row(final_row)
        if all(before[key] == after[key] for key in keys):
            continue
        trace = traces[case_id]
        changes.append({"case_id": case_id, "before": before[keys[0]], "after": after[keys[0]],
                        "unallocated_before": before[keys[1]], "unallocated_after": after[keys[1]],
                        "eligibility": [finding for finding in trace["m6_eligibility"] if finding["mandatory"]],
                        "independent_verifier": trace["independent_verifier"]["ok"]})
    return changes


def allocation_report(changes, before_stage="M5", after_stage="M6", heading="#"):
    def allocations(entries):
        return ", ".join(f"`{item['ad_variant_id']}` in `{item['scope']['scope_id']}` "
                         f"{usd(Decimal(str(item['allocation_usd'])))}" for item in entries) or "None"

    lines = [f"{heading} {before_stage} to {after_stage} allocation changes", "",
             f"{len(changes)} cases changed. The independent verifier accepted "
             f"{sum(item['independent_verifier'] for item in changes)} of them.", "",
             f"| Case | {before_stage} allocation | {after_stage} allocation | Unallocated {before_stage} → {after_stage} | "
             "Eligibility and evidence | Independent verifier |",
             "|---|---|---|---|---|---|"]
    for item in changes:
        reasons = []
        for finding in item["eligibility"]:
            sources = ", ".join(dict.fromkeys(f"{ref['detail'].split(']', 1)[0][1:]} `{ref['source_id']}`"
                                               for ref in finding["evidence"]))
            copy = next((ref["detail"].removeprefix("[catalog_copy] ") for ref in finding["evidence"]
                         if ref["detail"].startswith("[catalog_copy] ")), "")
            detail = f". Catalog wording: {copy}" if before_stage == "M6" and finding["status"] == "cleared" and copy else ""
            reasons.append(f"`{finding['ad_id']}` {finding['status']} for {finding['requirement']} ({sources}){detail}")
        balance = " → ".join(usd(Decimal(str(item[key]))) for key in ("unallocated_before", "unallocated_after"))
        verdict = "PASS" if item["independent_verifier"] else "FAIL"
        reason = "; ".join(reasons).replace("|", "\\|")
        lines.append(f"| {item['case_id']} | {allocations(item['before'])} | {allocations(item['after'])} | "
                     f"{balance} | {reason} | {verdict} |")
    return "\n".join(lines) + "\n"


def token_cost(item):
    if item.get("cache_hit") or item.get("cost_usd") is None:
        return Decimal(0)
    in_rate, cached_rate, out_rate = (Decimal(str(rate)) for rate in MODEL_TOKEN_PRICES[item["model"]])
    incoming, cached = item["input_tokens"], item.get("cached_input_tokens", 0)
    written = item.get("cache_write_tokens", 0)
    decisions = item["model"] == DECISIONS_MODEL and item["purpose"] == "decision"
    write_rate = Decimal(str(DECISIONS_CACHE_WRITE_PRICE if decisions else RESPONSE_CACHE_WRITE_PRICES[item["model"]]))
    return ((incoming - cached - written) * in_rate + cached * cached_rate + written * write_rate
            + (0 if decisions else item["output_tokens"] * out_rate)) / 1_000_000


def ledger(path):
    groups = defaultdict(Counter)
    items = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    total = Counter()
    for item in items:
        costs = token_cost(item)
        record = Counter(input=item["input_tokens"], output=item["output_tokens"],
                         cached=item.get("cached_input_tokens", 0), written=item.get("cache_write_tokens", 0),
                         reasoning=item.get("reasoning_tokens", 0), cost=costs,
                         recorded=Decimal(str(item.get("cost_usd") or 0)),
                         calls=int(not item.get("cache_hit")), hits=int(bool(item.get("cache_hit"))),
                         failed=int(item.get("status") == "error"), retries=int(item.get("attempt", 1) > 1))
        groups[item["model"], item["purpose"]].update(record)
        total.update(record)
    return items, groups, total


def usage_report(trace_dir, traces, final_stage="M6"):
    scored = trace_dir / "usage.jsonl"
    has_ledger = scored.is_file()
    items, groups, total = ledger(scored) if has_ledger else ([], defaultdict(Counter), Counter())
    rows = [
        "# Usage and cost", "", f"## {'Scored M4 run' if has_ledger else 'Deterministic offline run'}", "",
        "| Provider | Model | Purpose | Calls | Input | Output | Cached input | Cache writes | Reasoning | Cost |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    models = defaultdict(Counter)
    for (model, purpose), stat in sorted(groups.items()):
        models[model].update(stat)
        rows.append(f"| OpenAI | {model} | {purpose} | {stat['calls']:,} | {stat['input']:,} | {stat['output']:,} | "
                    f"{stat['cached']:,} | {stat['written']:,} | {stat['reasoning']:,} | ${stat['cost']:.4f} |")
    rows.extend(["", "| Model | Calls | Input | Output | Total tokens | Cost |",
                 "|---|---:|---:|---:|---:|---:|"])
    for model, stat in [*sorted(models.items()), ("All models", total)]:
        rows.append(f"| {model} | {stat['calls']:,} | {stat['input']:,} | {stat['output']:,} | "
                    f"{stat['input'] + stat['output']:,} | ${stat['cost']:.4f} |")
    source = trace_dir.parent
    summary_path = trace_dir / "summary.json"
    scored_summary = (json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {
        "escalated": sum(len(trace.get("agent_models", [])) > 1 for trace in traces.values()),
        "fallback": sum(bool(trace.get("used_baseline")) for trace in traces.values()),
    })
    m6_path = trace_dir / "m6_run.json"
    m6 = json.loads(m6_path.read_text(encoding="utf-8")) if m6_path.is_file() else None
    wall = scored.stat() if has_ledger else None
    # Saved model requests have durations but no per-call start timestamps.
    # On Windows the ledger creation-to-last-write interval includes both passes and any pause.
    start = getattr(wall, "st_birthtime", None)
    duration = f"{(wall.st_mtime - start) / 60:.2f} minutes" if start and wall.st_mtime >= start else "unavailable"
    if m6 and m6["paid_ledger_seconds"] is not None:
        duration = f"{m6['paid_ledger_seconds'] / 60:.2f} minutes"
    median_ms = median(item["latency_ms"] for item in items if not item.get("cache_hit")) if items else 0
    rows.extend(["", f"- {len(traces)} scored requests. Mean {(total['input'] + total['output']) / len(traces):,.1f} "
                 f"tokens and ${total['cost'] / len(traces):.5f} per scored request.",
                 f"- {scored_summary['escalated']} escalations, {scored_summary['fallback']} fallbacks, "
                 f"{total['retries']} transport retries, {total['failed']} failed calls and {total['hits']} response-cache hits.",
                 f"- {sum(bool(trace.get('agent_errors')) for trace in traces.values())} final case traces report an agent error or repair.",
                 (f"- Median provider request latency {median_ms:,.0f} ms. Scored ledger creation-to-last-write interval {duration}. "
                  "The ledger interval includes pauses and does not measure active compute time."
                  if has_ledger else "- No provider usage ledger is present; this deterministic run made no remote model calls."),
                 f"- Token-rate estimate ${total['cost']:.9f}. Recorded scored charges ${total['recorded']:.9f}. "
                 f"Absolute difference ${abs(total['cost'] - total['recorded']):.9f}. Cached input is a subset of input. Reasoning is a subset of output.",
                 "", "## Development reconciliation", "",
                 "| Run | Calls | Repriced cost | Ledger estimate |",
                 "|---|---:|---:|---:|"])
    names = {"m4-api-smoke", "m4-agent-smoke", "m4-benchmark-sol", "m4-benchmark-astra", "m4-media-benchmark"}
    development = Counter()
    for path in sorted(source.glob("*/usage.jsonl")):
        if path != scored and path.parent.name not in names and not path.parent.name.startswith("decision-benchmark-"):
            continue
        run_total = total if path == scored else ledger(path)[2]
        development.update(run_total)
        run_name = path.parent.name
        if path == scored and m6 and m6.get("model_calls") == 0 and m6.get("source"):
            run_name = f"{m6['source']} (inherited source ledger)"
        rows.append(f"| {run_name} | {run_total['calls']:,} | ${run_total['cost']:.6f} | "
                    f"${run_total['recorded']:.6f} |")
    rows.extend([f"| All M4 development, including scored | {development['calls']:,} | ${development['cost']:.6f} | "
                 f"${development['recorded']:.6f} |", ""])
    if has_ledger:
        rows.append(
            f"The scored run was {usd(total['cost'])}. Other M4 work was {usd(development['cost'] - total['cost'])}. "
            f"The accumulated cost was {usd(development['cost'])}. Earlier smoke and judge rows used the general input rate "
            "for some Responses cache writes. Repricing the recorded token categories reconciles the difference without modifying the raw logs."
        )
    else:
        rows.append("This offline report includes no provider charges; local Ollama usage is reported separately.")
    if m6:
        rows.extend(["", f"## {final_stage} final output", "",
                     f"{final_stage} reconstructed the final plan offline from the preserved {m6['source']} traces. "
                     f"It made {m6['model_calls']} additional API calls and spent {usd(m6['cost_usd'])}. "
                     "The paid ledger above belongs to the archived investigation and is included once.",
                     f"Cumulative development spend through {final_stage} was ${development['cost'] + Decimal(str(m6['cost_usd'])):.2f}."])
    return "\n".join(rows) + "\n", {"scored": str(total["cost"]), "development": str(development["cost"])}


def pipe(value):
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def evaluation_report(verdicts, comparison, fallbacks, samples, stats, mutations, prior=None, prior_m6=None,
                      final_stage="M6"):
    counts = Counter(verdict.level() for verdict in verdicts.values())
    rows = ["# Scored evaluation", "",
            f"{len(verdicts)} cases reviewed offline. {counts['PASS']} PASS, {counts['WARN']} WARN and {counts['FAIL']} FAIL. "
            "A FAIL is a checkable material defect. A WARN is a coverage, grounding or review gap. Overall status is the worst axis.",
            "", "| Axis | PASS | WARN | FAIL |", "|---|---:|---:|---:|"]
    for axis in AXES:
        c = Counter(item.level(axis) for item in verdicts.values())
        rows.append(f"| {axis} | {c['PASS']} | {c['WARN']} | {c['FAIL']} |")
    if prior is not None:
        before = prior["overall"]
        rows.extend(["", "## Frozen baselines", "", "| Stage | PASS | WARN | FAIL |", "|---|---:|---:|---:|",
                     f"| M5 audit of M4 output | {before['PASS']} | {before['WARN']} | {before['FAIL']} |"])
        if prior_m6:
            old = Counter(prior_m6["overall"])
            rows.append(f"| M6 at b6fefc8 | {old['PASS']} | {old['WARN']} | {old['FAIL']} |")
        rows.extend([f"| {final_stage} final | {counts['PASS']} | {counts['WARN']} | {counts['FAIL']} |", "",
                     "See [allocation_changes.md](allocation_changes.md) for changed amounts, eligibility findings, and verifier results."])
    rows.extend(["", "## M3 versus evaluated output", "", "| Change | Cases |", "|---|---:|"])
    for key, count in comparison.items():
        rows.append(f"| {key.replace('_', ' ').capitalize()} | {count} |")
    rows.extend(["", "## Coverage and limits", "",
                 f"- {samples['matched_allocations']}/{samples['cases']} sample allocations and "
                 f"{samples['matched_metrics']}/{samples['expected_metrics']} published metric values match. "
                 f"Independent decision recompute accepted {samples['verified']} sample rows.",
                 f"- Raw-source evidence coverage: {stats['evidence_coverage']['retrieved']} retrieved of "
                 f"{stats['evidence_coverage']['expected']} expected records; "
                 f"{stats['evidence_coverage']['confirmed']} confirmed, {stats['evidence_coverage']['pending']} pending, "
                 f"{stats['evidence_coverage']['unavailable']} unavailable, "
                 f"{stats['evidence_coverage']['excluded']} excluded delivery records, and "
                 f"{stats['evidence_coverage']['missing_mandatory']} unresolved mandatory requirements.",
                 f"- {stats['matched_semantic_cases']} scored cases had a matched shipped semantic judgment. "
                 f"{stats['semantic_answers']} answers were reused and {stats['new_calls']} new API calls were made.",
                 f"- {stats['retrieved_pairs']}/{stats['metric_pairs']} candidate pairs had a direct metrics lookup. "
                 f"{stats['direct_citations']}/{stats['citations']} formal citations appeared in successful tool results. "
                 f"{stats['inherited_citations']} came through the M3 baseline alone. "
                 f"{stats['media_cases']} cases had observations of a served asset.",
                 f"- A1 affects {stats['a1_cases']} cases and {stats['a1_scopes']} eligible scopes. "
                 f"{stats['a1_funded_cases']} cases funded {usd(stats['a1_cents'] / 100)} on those scopes. "
                 "An exclusion policy would require reconsidering that spend. This audit does not simulate its reallocation.",
                 "", "## Fallback review", ""])
    rows.extend(f"- `{case_id}` {reason}" for case_id, reason in fallbacks.items())
    if not fallbacks:
        rows.append("No final case used the baseline fallback.")
    rows.extend(["", "## Evaluator controls", "",
                 f"Unmodified `{mutations['case_id']}` received {mutations['control_verdict']}. "
                 "Each defect was injected into a separate in-memory copy.", "",
                 "| Case | Mutation | Verdict | Intended check |", "|---|---|---|---|"])
    rows.extend(f"| {item.get('case_id', mutations['case_id'])} | {item['mutation'].replace('_', ' ')} | "
                f"{item['verdict']} | {item['expected_check']} |"
                for item in mutations["mutations"])
    rows.extend(["", "## Case verdicts", "",
                 "| Case ID | Evidence | Reasoning | Decision | Verdict | Relevant steps | Reasons |",
                 "|---|---|---|---|---|---|---|"])
    for case_id, verdict in verdicts.items():
        details = [f"{axis} {severity} — {detail}" for axis in AXES for severity, _, detail in verdict.issues[axis]]
        reason = " • ".join(details) or "Relevant retrieval and independent recomputation support the shipped row."
        rows.append(f"| {case_id} | {' | '.join(verdict.level(axis) for axis in AXES)} | {verdict.level()} | "
                    f"{pipe(' · '.join(verdict.steps))} | {pipe(reason)} |")
    return "\n".join(rows) + "\n"
