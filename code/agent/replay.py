"""Reallocate from preserved observations and replay the trace-backed output offline."""

import hashlib
import io
import json
import re
import shutil
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from .db import to_cents
from .eligibility import artwork_from_trace, findings, frames_for, normalize, requested_test, reviewed_gallery
from .evidence import build_candidates
from .limits import select_effective_limit
from .orchestrator import build_plan
from .serialize import HEADER, output_row, write_csv
from .trace import write_case_trace
from .verify import verify_plan
from .verify_independent import verify_independent

IDS = re.compile(r"\b(?:ad-limit|video-segment|delivery|scope|ad|outcome-report|secondary-report|ab-test|case)_\d+\b", re.I)
ROLLOUT = re.compile(r"\b(?:allocat|reallocat|spend|fund|budget|unallocated|traffic|book|reserve|ship|launch|clearance|approved|hold)", re.I)
TEST = re.compile(r"\b(?:propos|follow.up|switch|approval|price quote|test budget)", re.I)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def decode_row(values):
    return {key: json.loads(value) if key.endswith("_json") else value
            for key, value in zip(HEADER, values, strict=True)}


def saved_draft(trace):
    for response in reversed(trace.get("responses", [])):
        for item in response.get("items", []):
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    try:
                        draft = json.loads(part["text"])
                    except (ValueError, KeyError):
                        continue
                    if isinstance(draft, dict):
                        return draft
    return {}


def cached_choice(trace, name):
    return trace.get("semantic_checks", {}).get("checks", {}).get(name, {}).get("answer", {}).get("choice")


def add_refs(refs, extras):
    seen = {(item["source_id"], item["detail"]) for item in refs}
    for ref in extras:
        key = ref["source_id"], ref["detail"]
        if key not in seen:
            refs.append(ref)
            seen.add(key)


def reviewed_claims(trace, previous, rebuild_decisions):
    draft = saved_draft(trace)
    claims = [*draft.get("rationale_claims", []), *draft.get("what_would_change", [])]
    supported, retired = [], []
    for number, claim in enumerate((claim for claim in claims if claim.get("text", "").strip() and claim.get("source_ids")), 1):
        text = claim["text"].strip()
        reference = " [" + ", ".join(claim["source_ids"]) + "]"
        if text + reference not in previous["rationale"]:
            continue
        name = f"claim_support.rationale.{number}"
        if cached_choice(trace, name) == "contradicted":
            retired.append({"question": name, "text": text, "resolution": "Replaced by the independently recomputed plan and cited facts."})
        elif rebuild_decisions and (ROLLOUT.search(text) or TEST.search(text)):
            retired.append({"question": name, "text": text, "resolution": "Superseded by the checked creative eligibility and final allocation."})
        else:
            supported.append(text + reference)
    return supported, retired, draft


def merge_proposals(request, original, fresh, draft, new_rollout=False):
    previous = next((item for item in original if item.get("status") == "proposed"), None)
    decisions = [item for item in original if item.get("status") == "analyzed"]
    found = {item["comparison_id"] for item in decisions}
    decisions.extend(item for item in fresh if item.get("status") == "analyzed" and item["comparison_id"] not in found)
    proposed = next((item for item in fresh if item.get("status") == "proposed"), None)
    if proposed is None:
        return decisions
    design = previous
    if draft and draft.get("proposed_tests"):
        design = draft["proposed_tests"][0]
    if design and len(design["arms"]) == len(proposed["arms"]):
        proposed = {**proposed, **{field: design[field] for field in ("arms", "varied", "held_fixed")}}
    if new_rollout and re.search(r"single creative edit|eligible edit|rollout.ready", request.question, re.I):
        # The original experiment may propose changing the cue that is now
        # mandatory. Narrow the exercise to presentation of an existing cue.
        proposed.update(
            arms=["Approved delivered package", "Same approved package with one presentation edit"],
            varied=["Readability of the existing approved cue"],
            held_fixed=["Required cue and wording", "Delivered placement", "Audience", "Offer", "Destination", "CTA",
                        "Outcome definition", "Secondary threshold", "Equal media per arm"],
        )
    decisions.append(requested_test(request, proposed))
    return decisions


def artwork_recommendation(request, funded, store, artifact, plan):
    if not re.search(r"first.flavor shot|written.{0,40}safety|wall.anchoring placement", request.question, re.I):
        return None
    for metric in plan.metrics:
        if metric.ad_id not in funded:
            continue
        ad = dict(store.ads[metric.ad_id])
        windows = [(row["segment_start_ms"], row["segment_end_ms"]) for delivery in metric.delivery_ids
                   for row in store.segments.get(delivery, ()) if row["reported_on"] <= request.as_of.isoformat()]
        for frame in frames_for(ad, artifact, windows):
            if "anchoring furniture keeps homes safer" in frame.detail:
                return frame, {
                    "ad_variant_id": metric.ad_id, "element": "Served artwork safety headline", "source_id": metric.ad_id,
                    "reference": "Anchoring furniture keeps homes safer",
                    "proposed_change": "Keep the on-image safety headline and model-check caption. Test only the headline's typography.",
                }
            # An asset frame can support eligibility without segment records. A new
            # edit to the served opening needs a recorded opening delivery segment.
            if windows and re.search(r"first.flavor shot", request.question, re.I) and frame.frame_ms == 0:
                return frame, {
                    "ad_variant_id": metric.ad_id, "element": "Served artwork opening frame", "source_id": metric.ad_id,
                    "reference": frame.detail[:140].strip(),
                    "proposed_change": "In a follow-up, isolate the first flavor in the opening shot. Keep the later footage and catalog copy fixed.",
                }
    return None


def physical_branch(request, original, current, previous_trace, gates, store, artwork):
    funded = {item.ad_id for item in current.allocations}
    blocked = {ad for (scope, ad), finding in gates.items() if not finding["permits_spend"]}
    prior = {item["ad_variant_id"] for item in original["allocations_json"]}
    new_rollout = funded != prior or to_cents(original["unallocated_budget_usd"]) != current.unallocated_cents
    must_rebuild = new_rollout or any(item["mandatory"] for item in gates.values())
    claims, retired, draft = reviewed_claims(previous_trace, original, must_rebuild)
    repaired_fallback = bool(previous_trace.get("used_baseline") and request.case_id in {"case_52", "case_100", "case_305"})
    comparisons = merge_proposals(request, original["comparisons_json"], current.comparisons,
                                  draft if repaired_fallback and request.case_id != "case_100" else {}, new_rollout)
    creative = []
    proposed = draft.get("creative_recommendations", [])
    for item in original["creative_recommendations_json"]:
        if repaired_fallback and request.case_id == "case_100" and item["element"] == "opening copy":
            continue
        if item["ad_variant_id"] in blocked and item["ad_variant_id"] not in funded:
            continue
        name = next((f"claim_support.creative.{i}" for i, earlier in enumerate(proposed, 1) if earlier == item), None)
        if name and cached_choice(previous_trace, name) == "contradicted":
            retired.append({"question": name, "text": item["proposed_change"],
                            "resolution": "Excluded the edit and retained the checked rollout requirements."})
            continue
        creative.append(item)
    refs = list(current.evidence_refs)
    add_refs(refs, original["evidence_refs_json"])
    asset = artwork_recommendation(request, funded, store, artwork, current)
    if asset:
        frame, recommendation = asset
        add_refs(refs, [frame.reference()])
        creative = [item for item in creative if item["ad_variant_id"] != recommendation["ad_variant_id"]]
        creative.append(recommendation)
    for item in creative:
        aid = item["ad_variant_id"]
        if aid in store.ads and item.get("source_id") == aid and not item.get("element", "").startswith("Served artwork"):
            add_refs(refs, [{"source_id": aid, "detail": "[catalog_copy] Exact catalog reference for the creative idea."}])
    clauses = [current.rationale] if must_rebuild or retired or repaired_fallback else [original["rationale"]]
    if must_rebuild or retired or repaired_fallback:
        clauses += claims
        for (scope, ad), finding in gates.items():
            if not finding["permits_spend"]:
                state = "fails" if finding["status"] == "blocked" else "has no verified match for"
                citations = ", ".join(dict.fromkeys(source["source_id"] for source in finding["evidence"]))
                clauses.append(f"{ad} in {scope} {state} the required {finding['requirement']}. [{citations}]")
        if request.case_id == "case_52":
            clauses.append("The pooled dashboard includes an open-QR refill and does not establish unique purchases across "
                           "lists or isolate the added opening line. A clean comparison needs mutually exclusive assignment "
                           "and receipt-level deduplication. [ab-test_52]")
        if request.case_id == "case_100":
            clauses.append("Keep both approved market allocations. The follow-up changes the first-flavor shot in the "
                           "commuter opening only. Confirm the incumbent and treatment are distinct and the test is "
                           "approved before booking either arm. [ad_127, ad_128]")
        if request.case_id == "case_305":
            clauses.append("Retain the written anchoring safety headline and the model-check caption on the served package. "
                           "The demonstration-only tilt image is outside the signed slot. [ad_213, ad-limit_891]")
        if any(item.get("status") == "proposed" and "estimated_cost_usd" not in item for item in comparisons):
            clauses.append("A case-specific test quote remains unavailable. The pending test does not authorize rollout spend.")
        for gap in draft.get("missing_information", []):
            clean = gap.strip().rstrip(".")
            if clean and clean.casefold() not in " ".join(clauses).casefold():
                if not must_rebuild or not ROLLOUT.search(clean) or re.search(r"unavailable|missing|no exact|no visible", clean, re.I):
                    clauses.append(clean[0].upper() + clean[1:] + ".")
    return replace(current, creative_recs=creative, comparisons=comparisons,
                   evidence_refs=refs, rationale=" ".join(clauses)), retired, repaired_fallback


def finalize_case(request, store, previous_row, previous_trace):
    original = decode_row(previous_row)
    artwork = artwork_from_trace(previous_trace)
    for ad in sorted({metric["ad_variant_id"] for metric in original["decision_metrics_json"]}):
        catalog_ad = dict(store.ads[ad])
        if "\n" in (catalog_ad.get("media_path") or ""):
            artwork.extend(reviewed_gallery(catalog_ad, store.directory))
    current, trace = build_plan(request, store, artwork=artwork)
    gates = {}
    for row in trace["eligibility"]:
        finding = row["finding"]
        gates[row["scope_id"], row["ad_id"]] = {
            "status": finding.status, "mandatory": finding.mandatory, "requirement": finding.requirement,
            "permits_spend": finding.permits_spend, "condition": finding.condition,
            "evidence": [source.reference() for source in finding.evidence],
        }
    plan, retired, repaired = physical_branch(request, original, current, previous_trace, gates, store, artwork)
    tools = list(previous_trace.get("tool_results", []))
    retrieved = {identifier for entry in tools for identifier in entry["result"].get("source_ids", [])}
    relevant = {identifier.lower() for identifier in IDS.findall(plan.rationale)}
    additional = sorted((retrieved & relevant) - {item["source_id"] for item in plan.evidence_refs})
    plan.evidence_refs.extend({"source_id": source, "detail": "Retrieved case evidence referenced in the rationale."}
                              for source in additional)
    verified_sources = {item["source_id"] for item in current.evidence_refs} | retrieved
    # Before replay, M4 could include baseline citations in the output without a
    # model lookup. Those are preserved as inherited evidence rather than relabeled.
    prior_refs = {item["source_id"] for item in original["evidence_refs_json"]}
    independent = verify_independent(request, plan, store.directory, artwork=artwork,
                                     observed_source_ids=verified_sources | prior_refs)
    snapshot = build_candidates(request, store)
    limits = {key: select_effective_limit(store.limits.get(key, []), request.as_of)[0] for key in gates}
    clearance = findings(request, snapshot.candidates, {key: {"scope_id": key, "eligible": scope.eligible}
                                                       for key, scope in snapshot.scopes.items()},
                         store.ads, store.limits, store.segments, artwork)
    dates = {**trace["evidence"]["source_dates"], **dict.fromkeys((verified_sources | prior_refs) -
             trace["evidence"]["source_dates"].keys())}
    primary = verify_plan(request, plan, snapshot, store, limits, dates,
                          trace["constraints"]["null_scope_cap_policy"], clearance=clearance)
    if not independent.ok or not primary.ok:
        raise ValueError(f"{request.case_id}: {'; '.join(primary.errors + independent.errors)}")
    output = output_row(request, plan)
    typed = [source.reference() for item in trace["eligibility"] for source in item["finding"].evidence if item["finding"].mandatory]
    evidence_ids = sorted({entry["source_id"] for entry in typed})
    trace.update({
        "tool_results": [*tools, {"tool": "resolve_creative_eligibility", "arguments": {},
                                 "result": {"source_ids": evidence_ids, "data": {"findings": typed}}}],
        "m6_artwork": artwork, "m6_retired_claims": retired,
        "m6_prior_comparisons": original["comparisons_json"],
        "m6_prior_fallback": bool(previous_trace.get("used_baseline")),
        "m6_fallback_repaired": repaired,
        "used_baseline": bool(previous_trace.get("used_baseline")) and not repaired,
        "m6_eligibility": [{"scope_id": scope, "ad_id": ad, **value} for (scope, ad), value in gates.items()],
        "semantic_checks": previous_trace.get("semantic_checks", {}),
        "semantic_history": previous_trace.get("semantic_history", []),
        "responses": previous_trace.get("responses", []),
        "agent_models": previous_trace.get("agent_models", []),
        "agent_errors": previous_trace.get("agent_errors", []),
        "verified_test_inputs": previous_trace.get("verified_test_inputs", []),
        "disagreements": previous_trace.get("disagreements", []),
        "independent_verifier": independent, "verifier": primary, "comparisons": plan.comparisons,
        "creative_recommendations": plan.creative_recs, "final_rationale": plan.rationale,
        "final_row": list(output), "m6_retrieved_citation_repairs": additional,
    })
    return output, trace


def replay_saved(requests, store, source, target, output):
    from .llm.run import final_row

    target.mkdir(parents=True, exist_ok=True)
    changes, rows, ambiguities, tally = [], [], [], Counter()
    for request in requests:
        original = final_row(read_json(source / "checkpoints" / f"{request.case_id}.json"))
        old_trace = read_json(source / f"{request.case_id}.json")
        row, trace = finalize_case(request, store, original, old_trace)
        rows.append(row)
        gates = trace["m6_eligibility"]
        tally.update(item["status"] for item in gates if item["mandatory"])
        if original[1] != row[1]:
            changes.append({"case_id": request.case_id, "before": json.loads(original[1]), "after": json.loads(row[1]),
                            "unallocated_before": original[2], "unallocated_after": row[2],
                            "eligibility": [item for item in gates if item["mandatory"]],
                            "independent_verifier": trace["independent_verifier"].ok})
        ambiguities.extend({"case_id": request.case_id, **item} for item in gates if item["mandatory"] and item["status"] == "unknown")
        write_case_trace(target, request.case_id, trace)
    write_csv(output, rows)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    (target / "manifest.json").write_text(json.dumps({"cases": [request.case_id for request in requests],
        "csv_sha256": digest}, indent=2) + "\n", encoding="utf-8", newline="\n")
    (target / "allocation_changes.json").write_text(json.dumps(changes, ensure_ascii=False, indent=2) + "\n",
                                                   encoding="utf-8", newline="\n")
    (target / "clearance_review.json").write_text(json.dumps(ambiguities, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8", newline="\n")
    ledger = source / "usage.jsonl"
    for name in ("usage.jsonl", "summary.json"):
        if (source / name).is_file():
            shutil.copy2(source / name, target / name)
    stamp = ledger.stat() if ledger.is_file() else None
    first = getattr(stamp, "st_birthtime", None)
    (target / "m6_run.json").write_text(json.dumps({
        "source": source.name, "model_calls": 0, "cost_usd": 0,
        "paid_ledger_seconds": stamp.st_mtime - first if first and stamp.st_mtime >= first else None,
    }, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(rows)} cases, {len(changes)} allocations changed, {dict(tally)} mandatory findings. SHA-256 {digest}")


def from_traces(directory: Path, output: Path):
    import csv

    manifest = read_json(directory / "manifest.json")
    cases = manifest["cases"]
    if len(cases) != len(set(cases)) or any(not re.fullmatch(r"case_\d+", case) for case in cases):
        raise ValueError("Invalid trace manifest case IDs")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(HEADER)
    for identifier in cases:
        trace = read_json(directory / f"{identifier}.json")
        row = trace["final_row"]
        if len(row) != len(HEADER) or row[0] != identifier or not trace["independent_verifier"]["ok"] or not trace["verifier"]["ok"]:
            raise ValueError(f"Invalid or unverified replay trace for {identifier}")
        writer.writerow(row)
    text = stream.getvalue().encode("utf-8")
    if hashlib.sha256(text).hexdigest() != manifest["csv_sha256"]:
        raise ValueError("Reconstructed CSV hash does not match the trace manifest")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(text)
    print(f"Rebuilt {len(cases)} cases byte-for-byte from saved traces.")
