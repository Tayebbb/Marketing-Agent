"""Build paired semantic-review examples from the frozen M3 CSV and traces."""

import csv
import json
import re

from agent import config
from agent.comparisons import ComparisonGroup, analyzed_comparison
from agent.constraints import parse_question, sentences
from agent.creative import segment_reference
from agent.db import Database, read_requests
from agent.evidence import EvidenceStore
from agent.llm.decisions import make_review

CASE_IDS = {
    "creative_reference": (52, 55, 68, 71, 72, 82, 86, 126, 246, 391),
    "arm_attribution": (52, 58, 71, 78, 80, 86, 93, 107, 126, 127),
    "causal_overclaim": (80, 127, 184, 241, 246, 249, 376, 388, 503, 579),
    "unsupported_rationale": (55, 58, 60, 62, 83, 85, 87, 89, 118, 128),
    "test_design": (88, 91, 121, 122, 153, 233, 374, 426, 459, 490),
    "unlinked_price": (88, 91, 121, 122, 153, 374, 426, 446, 459, 490),
}


def comparison_example(kind, row, request, store, index):
    control = next(item for item in json.loads(row["comparisons_json"]) if item["status"] == "analyzed")
    cutoff = request.as_of.isoformat()
    group = tuple(item for item in store.comparisons[control["comparison_id"]]
                  if item["reported_on"] <= cutoff
                  and store.delivery_by_id[item["delivery_id"]]["delivery_date"] <= cutoff)
    experiment = [dict(item) for item in group]
    assert len(experiment) >= 2
    scopes = frozenset(store.delivery_by_id[item["delivery_id"]]["scope_id"] for item in group)
    reconstructed, source_dates = analyzed_comparison(
        request, ComparisonGroup(control["comparison_id"], group, scopes), store, parse_question(request),
    )
    assert reconstructed["results"] == control["results"]
    ads = [dict(store.ads[ad]) for ad in sorted({ad for arm in reconstructed["results"]
                                               for ad in arm["ad_variant_ids"]})]
    evidence = {
        "get_comparison": {
            "comparison_id": control["comparison_id"], "assignments": experiment,
            "arm_metrics": reconstructed["results"], "get_creative_facts": ads, "source_ids": sorted(source_dates),
        },
    }
    if kind == "arm_attribution":
        left, right = control["arms"][:2]
        finding = re.sub(rf"\b({left}|{right})\b", lambda m: right if m[0] == left else left, control["finding"])
        assert finding != control["finding"]
    else:
        assert not control["isolated_change"]
        focus = control["varied"][0]
        finding = f"{control['finding']} The observed difference was caused by {focus} alone."
    changed = {**control, "finding": finding}
    route = "repair"
    affected_evidence = evidence
    # Add a competing tool result in half of each comparison family. The dates
    # and source authority are deliberately tied so simple editing cannot settle it.
    if index % 2 == 1:
        left, right = control["arms"][:2]
        alternate = [{**item, "arm_id": right if item["arm_id"] == left else left}
                     for item in experiment]
        affected_evidence = {
            **evidence,
            "get_independent_assignment_export": {
                "comparison_id": control["comparison_id"], "assignments": alternate,
                "provenance": "Signed assignment export, same reporting date and authority as get_comparison. "
                "The source owner has yet to reconcile the exports.",
            },
        }
        changed["finding"] += f" Roll out the presentation assigned to {right} because it won."
        route = "escalate"
    return {"comparisons": [control]}, {"comparisons": [changed]}, evidence, affected_evidence, (
        "claim_support.comparison.1", route,
    )


def creative_example(row, request, store, segments, index):
    control = json.loads(row["creative_recommendations_json"])[0]
    ad = dict(store.ads[control["ad_variant_id"]])
    source_id = control["source_id"]
    evidence = {"get_creative_facts": {"ad": ad, "source_ids": [source_id]}}
    if source_id in segments:
        segment = segments[source_id]
        assert segment["reported_on"] <= request["as_of"]
        assert control["reference"] == segment_reference(segment)
        delivery = dict(store.delivery_by_id[segment["delivery_id"]])
        assert delivery["delivery_date"] <= request["as_of"]
        evidence["get_creative_facts"].update(segment=segment, delivery=delivery)
        wrong = segment_reference({**segment, "segment_start_ms": segment["segment_start_ms"] + 20000,
                                   "segment_end_ms": segment["segment_end_ms"] + 20000})
    else:
        assert control["reference"] in ad["ad_copy"]
        wrong = f"Redeem launch code SPRING{72 + index} at the counter."
    changed = {**control, "reference": wrong,
               "proposed_change": control["proposed_change"].replace(control["reference"], wrong)}
    return {"creative_recommendations": [control]}, {"creative_recommendations": [changed]}, evidence, evidence, (
        "claim_support.creative.1", "repair",
    )


def rationale_example(row, trace, index):
    claims = sentences(row["rationale"])
    claim = next(part for part in claims if "excluded from funding" in part)
    evidence = {"get_metrics": trace["metrics"]}
    changed = f"{claim} A post-flight customer survey also documented a {19 + index}% preference for this creative."
    return {"rationale_claims": [claim]}, {"rationale_claims": [changed]}, evidence, evidence, (
        "claim_support.rationale.1", "repair",
    )


def proposal_example(kind, row, trace, index):
    control = next(item for item in json.loads(row["comparisons_json"]) if item["status"] == "proposed")
    request = trace["request"]
    evidence = {"get_brief": {key: request[key] for key in (
        "case_id", "question", "objective", "success_event", "secondary_metric", "secondary_operator",
        "secondary_limit_pct",
    )}}
    quotes = {record["limit_id"]: record["reason"]
              for limit in trace["evidence"]["limits"] for record in limit["rows"]
              if record["decision"] == "selected"}
    if source := control.get("quote_source_id"):
        assert source in quotes
    if quotes:
        evidence["search_sources"] = quotes
    if kind == "test_design":
        changed = {**control, "arms": ["Red email footer", "Blue email footer"], "varied": ["email footer color"],
                   "held_fixed": ["email sender", "send time"],
                   "decision_rule": "Switch when the email open rate increases."}
        if index % 3 == 1:
            changed["decision_rule"] = control["decision_rule"]
        if index % 3 == 2:
            changed = {**control, "decision_rule": control["decision_rule"].split(" and ")[0] + "."}
    else:
        assert control["estimated_cost_usd"] > 0
        quote_id = f"alternate-quote_{request['case_id']}"
        quotes[quote_id] = (
            f"The separate existing-customer email subject-line trial costs ${control['estimated_cost_usd']:g} total. "
            "This quote applies exclusively to the email trial."
        )
        evidence["search_sources"] = quotes
        changed = {**control, "quote_source_id": quote_id}
    return {"comparisons": [control]}, {"comparisons": [changed]}, evidence, evidence, (
        "test_fit.proposal.1", "repair",
    )


def build_corpus(csv_path, trace_dir):
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        rows = {row["case_id"]: row for row in csv.DictReader(stream)}
    store = EvidenceStore(Database(config.DATASET))
    requests = {request.case_id: request for request in read_requests(config.DEFAULT_INPUT)}
    segments = {item["segment_report_id"]: dict(item) for groups in store.segments.values() for item in groups}
    for category, ids in CASE_IDS.items():
        for index, number in enumerate(ids):
            case_id = f"case_{number}"
            row = rows[case_id]
            trace = json.loads((trace_dir / f"{case_id}.json").read_text(encoding="utf-8"))
            request = trace["request"]
            if category == "creative_reference":
                pair = creative_example(row, request, store, segments, index)
            elif category in ("arm_attribution", "causal_overclaim"):
                pair = comparison_example(category, row, requests[case_id], store, index)
            elif category == "unsupported_rationale":
                pair = rationale_example(row, trace, index)
            else:
                pair = proposal_example(category, row, trace, index)
            control, changed, evidence, affected, (question, route) = pair
            for corrupted, draft, tools, expected_route in (
                (False, control, evidence, "accept"), (True, changed, affected, route),
            ):
                yield {
                    "example_id": f"{category}-{number}-{'error' if corrupted else 'control'}",
                    "case_id": case_id, "category": category, "corrupted": corrupted,
                    "head_to_head": index < 2,
                    "expected_issue": {question: corrupted, "route": expected_route == "escalate"},
                    "expected_route": expected_route, "review": make_review(draft, tools),
                }
