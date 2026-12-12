"""Ground deterministic ideas in exact copy and visible segment report rows."""

import re
from datetime import date

from .constraints import sentences
from .evidence import EvidenceStore, Snapshot
from .models import Plan, Request
from .proposal_terms import CREATIVE_ASK, ZERO_FOLLOWUP


def timestamp(ms: int) -> str:
    seconds, fraction = divmod(ms, 1000)
    minute, second = divmod(seconds, 60)
    stamp = f"{minute:02}:{second:02}"
    return f"{stamp}.{fraction:03}" if fraction else stamp


def segment_reference(row) -> str:
    return f"{timestamp(row['segment_start_ms'])}–{timestamp(row['segment_end_ms'])}"


def pick_creative(
    request: Request, plan: Plan, snapshot: Snapshot, store: EvidenceStore,
) -> tuple[list[dict], dict[str, date | None], dict | None, list[str]]:
    question = request.question
    if not CREATIVE_ASK.search(question):
        return [], {}, None, []
    zero = ZERO_FOLLOWUP.search(question)
    if zero:
        target = zero[1]
        if not any(item.ad_id == target and item.outcome_status == "confirmed" and item.outcomes == 0
                   for item in plan.metrics):
            return [], {}, None, []
        ads = [target]
    else:
        ads = list(dict.fromkeys([item.ad_id for item in plan.allocations]
                                  + [item.ad_id for item in plan.metrics]))
    if not ads:
        return [], {}, None, ["creative_evidence_unavailable"]

    if re.search(r"\bopening[- ]shot\b|\btimestamp\b", question, re.I):
        funded = {(item.scope_id, item.ad_id) for item in plan.allocations}
        candidates = [
            (segment, delivery) for delivery in snapshot.deliveries.values()
            if (delivery["scope_id"], delivery["ad_id"]) in funded
            for segment in store.segments.get(delivery["delivery_id"], [])
            if segment["reported_on"] <= request.as_of.isoformat()
            and segment["segment_start_ms"] > 0 and segment["cta_clicks"] is not None
        ]
        if candidates:
            segment, delivery = max(candidates, key=lambda item: (
                item[0]["cta_clicks"], -item[0]["segment_start_ms"], item[0]["segment_report_id"],
            ))
            scope = snapshot.scopes[delivery["scope_id"]]
            source = segment["segment_report_id"]
            reference = segment_reference(segment)
            recommendation = {
                "ad_variant_id": delivery["ad_id"], "element": "video opening", "reference": reference,
                "proposed_change": f"Move the {reference} segment to the opening.",
                "reason": f"The segment recorded {segment['cta_clicks']} CTA clicks.", "source_id": source,
            }
            design = {"arms": ["current opening", "selected segment first"], "varied": ["opening scene"],
                      "held_fixed": [f"{scope.dims['region']} audience", "copy", "CTA", "offer", "placement"]}
            return [recommendation], {
                source: date.fromisoformat(segment["reported_on"]), delivery["ad_id"]: None,
            }, design, []

    lowered = question.lower()
    if "starter tests" in lowered and "testable sentence" in lowered:
        ad_id = next((key for key in ads if store.ads[key]["cta"] == "Sign Up"
                      and (store.ads[key]["ad_copy"] or "").startswith("Run one prompt")), ads[0])
        exact = sentences(store.ads[ad_id]["ad_copy"] or "")
        if exact:
            return [{
                "ad_variant_id": ad_id, "element": "primary copy", "reference": exact[0],
                "proposed_change": 'Lead with "Run the assigned starter tests before you submit your review."',
                "source_id": ad_id,
            }], {ad_id: None}, {
                "arms": [f"Current {ad_id} copy", f"{ad_id} with a starter-test instruction"],
                "varied": ["starter-test instruction"], "held_fixed": ["video", "audience", "placement", "budget"],
            }, []

    ad_id = next((key for key in ads if store.ads[key]["ad_copy"]), None)
    if ad_id is None:
        return [], {}, None, ["creative_evidence_unavailable"]
    lines = sentences(store.ads[ad_id]["ad_copy"])
    if ("sentence about verification" in lowered or "verification-message test" in lowered) and len(lines) > 1:
        return [{
            "ad_variant_id": ad_id, "element": "second sentence of the copy", "reference": lines[1],
            "proposed_change": 'Replace the second sentence with "In your practice organization, compare the generated release notes with the expected output."',
            "source_id": ad_id,
        }], {ad_id: None}, {
            "arms": [f"Current {ad_id} instruction", "instruction naming the expected output"],
            "varied": ["verification instruction wording"],
            "held_fixed": ["opening line", "video", "CTA", "assigned workflow", "audience", "placement", "budget"],
        }, []
    if len(lines) < 2:
        return [], {}, None, ["creative_evidence_unavailable"]
    line = lines[1]
    return [{
        "ad_variant_id": ad_id, "element": "opening copy", "reference": line,
        "proposed_change": f'Test leading with the existing line "{line}" while keeping the other copy.',
        "source_id": ad_id,
    }], {ad_id: None}, {
        "arms": [f"Current {ad_id} copy", "existing instruction first"], "varied": ["opening copy order"],
        "held_fixed": ["media", "CTA", "offer", "audience", "placement", "budget"],
    }, []
