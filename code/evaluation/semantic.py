"""Use an M4 judgment only where its reviewed subject matches the shipped output."""

import json
import hashlib
from collections import Counter

from .audit import load_json

LIMIT = 60


def final_draft(trace):
    for response in reversed(trace.get("responses", [])):
        for item in response.get("items", []):
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    try:
                        value = json.loads(part["text"])
                    except (ValueError, KeyError):
                        continue
                    if isinstance(value, dict) and "rationale_claims" in value:
                        return value
    return {}


def reusable_answers(trace, row, checkpoint, cache_dir):
    if trace.get("used_baseline") or trace.get("m6_prior_fallback"):
        return {}, "rejected draft"
    review = trace.get("semantic_checks", {})
    checks = review.get("checks", {})
    disk = {}
    for call in review.get("calls", []):
        digest = call.get("input_hash", "")
        if len(digest) == 64 and all(char in "0123456789abcdef" for char in digest):
            path = cache_dir / f"{digest}.json"
            if path.is_file():
                disk.update({answer["name"]: answer for answer in load_json(path) if answer.get("name")})
    draft = final_draft(trace)
    matches = set()
    for index, creative in enumerate(draft.get("creative_recommendations", []), 1):
        if creative in row["creative_recommendations_json"]:
            matches.add(f"claim_support.creative.{index}")
    claims = [*draft.get("rationale_claims", []), *draft.get("what_would_change", [])]
    for index, claim in enumerate((claim for claim in claims if claim["text"].strip() and claim["source_ids"]), 1):
        cited_text = claim["text"].strip() + " [" + ", ".join(claim["source_ids"]) + "]"
        if cited_text in row["rationale"]:
            matches.add(f"claim_support.rationale.{index}")
    # M4 often evaluated the draft's wording while shipping independently generated findings.
    for index, comparison in enumerate(draft.get("selected_comparisons", []), 1):
        if any(comparison["comparison_id"] == item.get("comparison_id") and comparison["finding"] == item.get("finding")
               for item in row["comparisons_json"]):
            matches.add(f"claim_support.comparison.{index}")
    prior_comparisons = trace.get("m6_prior_comparisons")
    if prior_comparisons is None and checkpoint:
        prior_comparisons = json.loads(checkpoint["row"][5])
    if prior_comparisons == row["comparisons_json"]:
        matches.update(name for name in checks.keys() | disk.keys() if name.startswith("test_fit."))
    answers = {}
    for name in sorted(matches & (checks.keys() | disk.keys())):
        answer = checks.get(name, {}).get("answer") or disk.get(name, {})
        if disk.get(name) and answer != disk[name]:
            continue
        if answer.get("type") == "choice":
            answers[name] = answer
    return answers, "shipped match" if answers else "no matched judgment"


def apply_semantic(verdict, answers, origin, calibration):
    from agent.llm.decisions import choice_outcome, trigger_enabled

    causes = Counter()
    for name, answer in answers.items():
        kind = name.split(".", 1)[0]
        if kind in ("claim_support", "test_fit") and choice_outcome(name, answer):
            severity = "FAIL" if trigger_enabled(calibration, kind) else "WARN"
            verdict.flag("Reasoning", severity, "semantic_" + kind, f"{name} returned {answer['choice']} ({origin})")
            causes[answer["choice"]] += 1
    verdict.stats.update(semantic_answers=len(answers), semantic_origin=origin, semantic_flags=sum(causes.values()))
    verdict.steps.append(f"semantic {len(answers)} matched answers")


def gap_review(row, trace):
    subjects = {f"claim_support.creative.{i}": item for i, item in enumerate(row["creative_recommendations_json"], 1)}
    for i, item in enumerate(row["comparisons_json"], 1):
        kind = "test_fit.proposal" if item.get("status") == "proposed" else "claim_support.comparison"
        subjects[f"{kind}.{i}"] = item
    subjects["claim_support.rationale.1"] = row["rationale"]
    if len(subjects) > 400:
        raise ValueError("A semantic-gap case must fit in one request")
    tool_evidence = [{"tool": name, "result": result} for name, _, result in trace]
    return {"subjects": subjects, "tool_results": tool_evidence}


def fill_gaps(cases, log_path, cache_dir, *, limit=LIMIT, client_factory=None, ledger=None, budget_usd=5.0):
    """Spend at most 60 attempts across invocations of this run ledger."""
    from agent.llm.decisions import Decisions
    from agent.llm.ledger import Ledger

    if not 0 <= limit <= LIMIT:
        raise ValueError("Semantic-gap cap must be between zero and 60")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lock = log_path.with_suffix(".lock")
    reservations = log_path.with_name("attempts.jsonl")
    judgments = log_path.with_name("judgments.jsonl")
    with lock.open("x", encoding="utf-8"):
        pass
    try:
        attempts = [json.loads(line) for line in reservations.read_text(encoding="utf-8").splitlines()] if reservations.exists() else []
        if not attempts and log_path.exists():
            attempts = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            reservations.write_text("".join(json.dumps(item) + "\n" for item in attempts), encoding="utf-8")
        known = {item["key"]: item["answers"] for item in
                 (json.loads(line) for line in judgments.read_text(encoding="utf-8").splitlines())} if judgments.exists() else {}
        candidates = [(identifier, review, hashlib.sha256(
            json.dumps([identifier, review], ensure_ascii=False, sort_keys=True).encode()).hexdigest())
            for identifier, review in cases]
        results = {identifier: known[key] for identifier, _, key in candidates if key in known}
        visited = {item["case_id"] for item in attempts}
        remaining = max(0, limit - len(attempts))
        eligible = [(identifier, review, key) for identifier, review, key in candidates
                    if identifier not in visited and key not in known][:remaining]
        if not eligible:
            return results
        if client_factory is None:
            from openai import OpenAI
            client_factory = lambda: OpenAI(max_retries=0, timeout=45, base_url="https://api.openai.com/v1")
        with client_factory() as client:
            wrapper = Decisions(client, log_path, cache_dir, ledger=ledger or Ledger(log_path, stop_usd=budget_usd))
            for identifier, review, key in eligible:
                with reservations.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(json.dumps({"case_id": identifier, "key": key}) + "\n")
                answers, _ = wrapper.evaluate(identifier, review)
                results[identifier] = {name: answer for name, answer in answers.items() if answer.get("type") == "choice"}
                with judgments.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(json.dumps({"key": key, "answers": results[identifier]}, ensure_ascii=False) + "\n")
        return results
    finally:
        lock.unlink()
