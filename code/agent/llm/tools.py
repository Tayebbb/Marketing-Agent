"""Read-only, case-bound tools for the Responses loop."""

import json
import re
from datetime import date
from pathlib import Path

from ..comparisons import analyzed_comparison, find_comparisons
from ..creative import segment_reference
from ..proposal_terms import CREATIVE_ASK, ZERO_FOLLOWUP
from ..serialize import metric_row, output_row
from .decisions import json_text

SCHEMAS = {
    "get_brief": ("Read the current client's request and campaign brief.", {}),
    "list_candidates": ("List candidate ads and their delivery scopes.", {}),
    "get_metrics": ("Read cutoff-safe metrics for an ad and scope from list_candidates.", {"ad": "string", "scope": "string"}),
    "get_limits": ("Read case-bound selected and visible limit notes and parsed rules.", {}),
    "find_comparisons": ("List available completed comparisons and their arms.", {}),
    "get_comparison": ("Read a listed comparison and independently computed arm results.", {"comparison_id": "string"}),
    "get_creative_facts": ("Read exact ad copy and available timestamp references.", {"ad": "string"}),
    "search_sources": ("Search visible source text for a short price, timing or creative term.", {"query": "string"}),
    "inspect_media": ("Inspect this ad's image or video frames for a concrete visual question.",
                      {"ad": "string", "question": "string"}),
    "run_allocator": ("Read the amount plan computed with binding deterministic constraints.", {}),
    "run_verifier": ("Read the allocator plan's deterministic verifier results.", {}),
}

TOOL_DEFINITIONS = [
    {"type": "function", "name": name, "description": description, "strict": True,
     "parameters": {"type": "object", "properties": {key: {"type": kind} for key, kind in properties.items()},
                    "required": list(properties), "additionalProperties": False}}
    for name, (description, properties) in SCHEMAS.items()
]


def load_briefs(directory):
    result = {}
    for path in sorted(Path(directory).glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if match := re.search(r"`(campaign_\d+)`", text):
            result[match[1]] = text
    return result


class CaseTools:
    def __init__(self, request, store, plan, trace, briefs, vision=None):
        self.request, self.store, self.plan, self.trace = request, store, plan, trace
        self.brief = briefs.get(request.campaign_id, "")
        self.vision = vision
        self.cutoff = request.as_of.isoformat()
        self.case_ads = {metric.ad_id for metric in plan.metrics}
        self.scopes = {metric.scope_id for metric in plan.metrics}
        self.results = []
        self.source_dates = dict(trace["evidence"]["source_dates"])
        self.returned_ids = {request.case_id}
        self.groups = None

    def call(self, name, arguments):
        if name not in SCHEMAS or set(arguments) != set(SCHEMAS[name][1]) or any(
            not isinstance(value, str) for value in arguments.values()
        ):
            return {"error": "Unknown tool or invalid arguments.", "source_ids": []}
        try:
            body, ids = getattr(self, name)(**arguments)
            result = {"data": json.loads(json_text(body)), "source_ids": sorted(set(ids))}
        except (KeyError, ValueError) as exc:
            result = {"error": str(exc), "source_ids": []}
        self.returned_ids.update(result["source_ids"])
        self.results.append({"tool": name, "arguments": arguments, "result": result})
        return result

    def get_brief(self):
        creative_allowed = CREATIVE_ASK.search(self.request.question) and (
            not ZERO_FOLLOWUP.search(self.request.question) or bool(self.plan.creative_recs)
        )
        proposes = next((item for item in self.plan.comparisons if item["status"] == "proposed"), None)
        return {"request": self.request, "campaign_brief": self.brief,
                "creative_recommendation_allowed": bool(creative_allowed),
                "proposal_arm_count": len(proposes["arms"]) if proposes else None,
                "test_price_already_resolved": bool(proposes and "estimated_cost_usd" in proposes)}, [self.request.case_id]

    def list_candidates(self):
        self.source_dates.update(dict.fromkeys(self.case_ads))
        return [{"ad": item.ad_id, "scope": item.scope_id} for item in self.plan.metrics], (
            self.case_ads | self.scopes
        )

    def get_metrics(self, ad, scope):
        matches = [item for item in self.plan.metrics if item.ad_id == ad and item.scope_id == scope]
        if not matches:
            raise ValueError("Choose a pair from list_candidates.")
        item = matches[0]
        self.source_dates[ad] = None
        return metric_row(self.request, item), [ad, scope, *item.delivery_ids, *item.outcome_report_ids,
                                               *item.secondary_report_ids]

    def get_limits(self):
        notes = [row for item in self.trace["evidence"]["limits"] for row in item["rows"]
                 if max(row["reported_on"], row["effective_on"]) <= self.cutoff]
        return {"visible_notes": notes, "parsed_rules": self.trace["constraints"]["parsed"]}, [
            row["limit_id"] for row in notes
        ]

    def find_comparisons(self):
        if self.groups is None:
            self.groups = {item.comparison_id: item for item in find_comparisons(
                self.request.campaign_id, self.case_ads, self.scopes, self.request.as_of, store=self.store,
            ) if self.scopes & item.scope_ids}
        return [{"comparison_id": item.comparison_id, "arms": sorted({row["arm_id"] for row in item.rows})}
                for item in self.groups.values()], self.groups.keys()

    def get_comparison(self, comparison_id):
        self.find_comparisons()
        item, sources = analyzed_comparison(self.request, self.groups[comparison_id], self.store,
                                           self.trace["constraints"]["parsed"])
        self.source_dates.update(sources)
        return {"comparison": item, "assignments": [dict(row) for row in self.groups[comparison_id].rows]}, sources

    def get_creative_facts(self, ad):
        if ad not in self.case_ads:
            raise ValueError("Choose a case ad from list_candidates.")
        segments = []
        for delivery in self.trace["evidence"]["deliveries"]:
            if delivery["ad_id"] != ad:
                continue
            for row in self.store.segments.get(delivery["delivery_id"], []):
                if row["reported_on"] <= self.cutoff:
                    segments.append({**dict(row), "reference": segment_reference(row)})
                    self.source_dates[row["segment_report_id"]] = date.fromisoformat(row["reported_on"])
        self.source_dates[ad] = None
        return {"ad": dict(self.store.ads[ad]), "segments": segments}, [ad, *(row["segment_report_id"] for row in segments)]

    def source_texts(self):
        notes, _ = self.get_limits()
        texts = {self.request.case_id: self.request.question}
        texts.update({row["limit_id"]: row["reason"] for row in notes["visible_notes"] if row["reason"]})
        for comparison_id in self.find_comparisons()[1]:
            texts[comparison_id] = "\n".join(" ".join(row[key] for key in ("changed_element", "held_fixed")
                                                      if row[key]) for row in self.groups[comparison_id].rows)
        return texts

    def search_sources(self, query):
        keywords = re.findall(r"\w+|\$", query.casefold())[:10]
        items = {source: text for source, text in self.source_texts().items()
                 if any(word in text.casefold() for word in keywords)}
        if self.brief and any(word in self.brief.casefold() for word in keywords):
            items["campaign_brief"] = self.brief
        return items, [source for source in items if source != "campaign_brief"]

    def inspect_media(self, ad, question):
        body, ids = self.get_creative_facts(ad)
        if self.vision is None:
            return {"status": "vision unavailable", **body}, ids
        return self.vision(self.request.case_id, body, question), ids

    def run_allocator(self):
        row = output_row(self.request, self.plan)
        return {"allocations": json.loads(row[1]), "unallocated_budget_usd": row[2],
                "baseline_rationale": self.plan.rationale}, [self.request.case_id, *self.scopes, *self.case_ads]

    def run_verifier(self):
        return {key: self.trace[key] for key in ("verifier", "independent_verifier")}, [self.request.case_id]


def quote_supported(quote, sources):
    text = sources.get(quote["source_id"], "")
    exact = quote["quote"]
    value = str(quote["value"])
    matches = re.findall(r"(?<!\w)\d[\d,]*(?:\.\d+)?", exact)
    return bool(exact.strip() and exact in text and any(
        float(token.replace(",", "")) == float(value) for token in matches
    ))
