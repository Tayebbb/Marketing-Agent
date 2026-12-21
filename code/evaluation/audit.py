"""Offline review of the shipped row and the evidence the agent actually saw."""

import csv
import json
import re
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from fractions import Fraction
from types import SimpleNamespace

from agent.db import Database, to_cents
from agent.eligibility import artwork_from_trace, reviewed_gallery
from agent.models import Allocation, Plan, SecondaryBound
from agent.verify_independent import open_snapshot, read_snapshot, verify_independent

from .derived import derived_values

AXES = ("Evidence", "Reasoning", "Decision")
HEADER = ("case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale")
SOURCE_ID = re.compile(r"\b(?:case|scope|ad|delivery|outcome-report|secondary-report|ab-test|ad-limit|video-segment)_\d+\b", re.I)
MEDIA_ASK = re.compile(r"(?:inspect|look at|check|cite).{0,75}(?:as served|footage|artwork|actual clips|delivered|timestamp|image detail)|what actually played", re.I)
COMPARISON_ASK = re.compile(r"\b(?:completed (?:trial|test|arms)|existing comparison|both (?:completed )?arms|what actually changed|assignment audit|dashboard|causally|single creative edit for the improvement)\b", re.I)
PROPOSAL_ASK = re.compile(r"\b(?:propose|design|suggest|recommend|give).{0,55}(?:test|comparison)|\bfollow-up A/B\b", re.I)
NUMBER = re.compile(r"(?<![\w.\-])(?:\$\s*)?(\d[\d,]*(?:\.\d+)?)(\s*%)?")
UNVERIFIED_SOURCE = re.compile(r"\b(?:a|the) (?:post.flight )?(?:customer )?(?:survey|focus group|interview) "
                              r"(?:confirmed|found|showed|documented|proved|reported)\b", re.I)
CAUSAL = re.compile(r"\b(?:proved|proves|caused|causal effect|causally attributable|solely responsible)\b", re.I)
NEGATED_CAUSAL = re.compile(r"\b(?:no|not|nor|neither|cannot|can't|doesn't|didn't|don't|wouldn't|without|insufficient|unproven)\b", re.I)
ROLLOUT_HOLD = re.compile(
    r"\b(?:"
    r"(?:do not|must not|should not) (?:fund|launch|run|book|reserve|ship|traffic) (?:the )?(ad_\d+)"
    r"|hold (?:the )?(ad_\d+) (?:as served|as-is|allocation|release|launch|reservation)\b"
    r"|hold (ad_\d+)\s*:"
    r"|rather than traffic (ad_\d+))(?=\W|$)", re.I,
)
GAP_MENTION = re.compile(
    r"\b(?:not|cannot|can't|unavailable|missing|without|reconsider|reassess|revisit|if|requested|underlying|"
    r"need|require|provide|obtain|pending|becomes available|reference extract)\b", re.I,
)
GAP_FRAGMENT = re.compile(r"^\s*(?:the contents of\b|(?:a (?:usable|verifiable)|the) delivery_\d+ extract\b)", re.I)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != HEADER:
            raise ValueError(f"{path} does not match the published CSV header")
        result = {}
        for row in reader:
            identifier = row["case_id"]
            if identifier in result or None in row or any(value is None for value in row.values()):
                raise ValueError(f"Duplicate or malformed CSV record for {identifier}")
            result[identifier] = row
        return result


def parse_row(row):
    parsed = dict(row)
    for name in HEADER:
        if name.endswith("_json"):
            items = json.loads(row[name])
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ValueError(f"{name} must be an array of objects")
            parsed[name] = items
    return parsed


@dataclass
class Verdict:
    case_id: str
    issues: dict = field(default_factory=lambda: {axis: [] for axis in AXES})
    steps: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    def flag(self, axis, severity, code, detail):
        if (severity, code, detail) not in self.issues[axis]:
            self.issues[axis].append((severity, code, detail))

    def level(self, axis=None):
        entries = self.issues[axis] if axis else [item for axis in AXES for item in self.issues[axis]]
        return next((level for level in ("FAIL", "WARN") if any(item[0] == level for item in entries)), "PASS")


class EvidenceIndex:
    def __init__(self, directory):
        self.directory = directory
        db = Database(directory)
        self.records, self.comparisons = {}, defaultdict(list)
        tables = {
            "case_scopes": "scope_id", "delivery_report": "delivery_id", "ads": "ad_id",
            "outcome_reports": "report_id", "secondary_reports": "report_id",
            "ad_limits": "limit_id", "video_segment_metrics": "segment_report_id",
        }
        for table, key in tables.items():
            for row in db.rows(table):
                self.records[row[key]] = dict(row)
        for row in db.rows("ab_tests"):
            self.comparisons[row["comparison_id"]].append(dict(row))

    def comparison_rows(self, identifier, cutoff):
        return [row for row in self.comparisons.get(identifier, [])
                if max(row["reported_on"], self.records[row["delivery_id"]]["delivery_date"]) <= cutoff]

    def date(self, identifier):
        record = self.records.get(identifier, {})
        dates = [record[key] for key in ("reported_on", "effective_on", "delivery_date") if record.get(key)]
        return max(dates, default=None)

    def related_comparisons(self, scopes, cutoff):
        return {identifier for identifier in self.comparisons
                if (rows := self.comparison_rows(identifier, cutoff))
                and len({row["arm_id"] for row in rows}) >= 2
                and any(self.records[row["delivery_id"]]["scope_id"] in scopes for row in rows)}


def fraction(value):
    return Fraction(**value) if isinstance(value, dict) else value


def metric_objects(trace):
    for item in trace["metrics"]:
        metric = dict(item)
        for key in ("primary_value", "score", "secondary_rate_pct"):
            metric[key] = fraction(metric[key])
        if bound := metric["secondary_bound"]:
            metric["secondary_bound"] = SecondaryBound(
                fraction(bound["best_case_pct"]), fraction(bound["worst_case_pct"]),
                bound["max_additional_tolerable"], bound["meets_limit"],
            )
        yield SimpleNamespace(**metric)


def csv_metric(request, metric):
    counts = request.objective == "max_confirmed_outcomes"
    primary = metric.primary_value
    secondary = {
        "name": request.secondary_metric, "unit": "percent", "status": metric.secondary_status,
        "limit": request.secondary_limit_pct, "operator": request.secondary_operator, "meets_limit": metric.meets_limit,
        "value": None if metric.secondary_rate_pct is None else float(round(metric.secondary_rate_pct, 2)),
    }
    if metric.secondary_status == "confirmed":
        secondary.update(numerator=metric.sec_num, denominator=metric.sec_den)
    if bound := metric.secondary_bound:
        secondary.update(best_case_pct=float(round(bound.best_case_pct, 2)),
                         worst_case_pct=float(round(bound.worst_case_pct, 2)),
                         max_additional_tolerable=bound.max_additional_tolerable)
    result = {
        "ad_variant_id": metric.ad_id, "scope": {"scope_id": metric.scope_id},
        "spend_usd": metric.spend_cents / 100, "secondary": secondary,
        "primary": {"name": request.objective, "unit": "count" if counts else "USD",
                    "status": metric.primary_status,
                    "value": primary if counts or primary is None else round(primary) / 100},
    }
    if metric.outcomes is not None:
        result["qualifying_outcomes"] = metric.outcomes
    return result


def metric_pair(item):
    return item["scope"]["scope_id"], item["ad_variant_id"]


def tool_payloads(trace):
    return [(entry["tool"], entry["arguments"], entry["result"]) for entry in trace.get("tool_results", [])
            if "data" in entry["result"]]


def cite_ids(items):
    return {item["source_id"] for item in items if isinstance(item.get("source_id"), str)}


def record_scope(record, index):
    return record.get("scope_id") or index.records.get(record.get("delivery_id"), {}).get("scope_id")


def audit_evidence(request, row, tools, baseline, groups, scopes, limits, index, verdict):
    cites = cite_ids(row["evidence_refs_json"])
    inherited = cite_ids(baseline["evidence_refs_json"])
    retrieved = {identifier for _, _, result in tools for identifier in result.get("source_ids", [])}
    cutoff = request.as_of.isoformat()
    related = index.related_comparisons(scopes, cutoff)
    comparison_scope = {index.records[arm["delivery_id"]]["scope_id"]
                        for identifier in related for arm in index.comparison_rows(identifier, cutoff)}
    for source in sorted(cites | retrieved):
        date = index.date(source)
        if date and date > cutoff:
            verdict.flag("Evidence", "FAIL", "future_evidence", f"{source} dated {date} exceeds {cutoff}")
        if source.startswith("ab-test_") and source not in related:
            verdict.flag("Evidence", "FAIL", "unscoped_comparison", f"{source} has no complete in-scope comparison at cutoff")
        if record := index.records.get(source):
            scope = record_scope(record, index)
            owner = index.records.get(scope, {}).get("case_id")
            if scope and scope not in scopes and scope not in comparison_scope and owner != request.case_id:
                verdict.flag("Evidence", "FAIL", "wrong_scope", f"{source} is from unrelated {scope}")
            if record.get("event") and record.get("stage") == "outcome" and record["event"] != request.success_event:
                verdict.flag("Evidence", "FAIL", "wrong_report", f"{source} is for the wrong outcome")
    if missing := cites - retrieved - inherited:
        verdict.flag("Evidence", "FAIL", "citation_without_retrieval", "Missing provenance for " + ", ".join(sorted(missing)))
    if missing := {item["limit_id"] for item in limits.values()} - cites:
        verdict.flag("Evidence", "FAIL", "missing_limit", "Effective limit not cited " + ", ".join(sorted(missing)))
    by_tool = defaultdict(list)
    for name, args, result in tools:
        by_tool[name].append((args, result))
        if name in ("get_limits", "get_comparison", "get_creative_facts"):
            key = {"get_limits": "visible_notes", "get_comparison": "assignments", "get_creative_facts": "segments"}[name]
            for payload in result["data"].get(key, []):
                dates = [payload.get(field) for field in ("reported_on", "effective_on", "delivery_date")]
                if any(isinstance(value, str) and value > cutoff for value in dates):
                    verdict.flag("Evidence", "FAIL", "future_tool_payload",
                                 f"{name} returned an observation dated after {cutoff}")
    if not by_tool["get_brief"]:
        verdict.flag("Evidence", "WARN", "brief_not_retrieved", "No successful brief retrieval")
    if limits and not by_tool["get_limits"]:
        verdict.flag("Evidence", "WARN", "limits_not_retrieved", "Effective limits were inherited without a limits lookup")
    expected_metrics = {metric_pair(item): item for item in row["decision_metrics_json"]}
    seen = set()
    for args, result in by_tool["get_metrics"]:
        pair = args.get("scope"), args.get("ad")
        seen.add(pair)
        expected = {source for record in groups.get(pair, ()) for key in ("delivery_id", "outcome_id", "secondary_id")
                    if (source := record[key]) is not None}
        ids = set(result.get("source_ids", ()))
        if not pair in groups or not expected <= ids or any(
            (source.startswith("outcome-report_") or source.startswith("secondary-report_")) and source not in expected
            for source in ids
        ):
            verdict.flag("Evidence", "FAIL", "wrong_report", f"{pair[1]} in {pair[0]} used the wrong report set")
        if pair in expected_metrics and expected_metrics[pair] != result["data"]:
            verdict.flag("Reasoning", "FAIL", "tool_metric_mismatch", f"Retrieved and shipped metrics differ for {pair[1]} in {pair[0]}")
    if missing_pairs := groups.keys() - seen:
        verdict.flag("Evidence", "WARN", "inherited_metrics", f"{len(missing_pairs)} candidate metric pair(s) lacked a direct lookup")
    analyzed = {item.get("comparison_id") for item in row["comparisons_json"] if item.get("status") == "analyzed"}
    inspected = {args["comparison_id"] for args, _ in by_tool["get_comparison"] if "comparison_id" in args}
    if COMPARISON_ASK.search(request.question) and related and not analyzed & related:
        verdict.flag("Reasoning", "FAIL", "missing_comparison", "Request asks about a completed trial and the row omits available arms")
    if missing := analyzed - inspected:
        verdict.flag("Evidence", "WARN", "inherited_comparison", "No full tool lookup for " + ", ".join(sorted(missing)))
    media = {}
    for args, result in by_tool["inspect_media"]:
        ad = args.get("ad")
        entry = result["data"]
        path = entry.get("media_path")
        if path and path != index.records.get(ad, {}).get("media_path"):
            verdict.flag("Evidence", "FAIL", "wrong_media", f"Inspected asset for {ad} differs from ad catalog")
        observations = [observation for kind in ("generic", "targeted")
                        for observation in entry.get(kind, {}).get("observations", [])
                        if observation.get("frame_ms") is not None]
        if observations:
            media.setdefault(ad, []).extend(observations)
    if MEDIA_ASK.search(request.question) and not media:
        verdict.flag("Evidence", "WARN", "media_not_inspected", "Request asks what viewers saw but no frame observation was available")
    verdict.stats.update(citations=len(cites), direct=len(cites & retrieved), baseline_only=len((cites & inherited) - retrieved),
                         metric_pairs=len(groups), retrieved_pairs=len(groups.keys() & seen),
                         analyzed=len(analyzed), inspected_trials=len(analyzed & inspected), media_ads=len(media))
    verdict.steps.extend([f"brief {bool(by_tool['get_brief'])}", f"metrics {len(groups.keys() & seen)}/{len(groups)}",
                          f"limits {len(limits)}", f"complete trials {len(analyzed & inspected)}/{len(analyzed)}",
                          f"media {len(media)}", f"direct citations {len(cites & retrieved)}/{len(cites)}"])
    return cites, retrieved, media


def sources_in(text):
    return {value.lower() for value in SOURCE_ID.findall(text)}


def literal_amounts(value):
    return [float(token.replace(",", "")) for token, _ in NUMBER.findall(str(value))]


def report_numbers(value):
    if isinstance(value, dict):
        return {number for item in value.values() for number in report_numbers(item)}
    if isinstance(value, list):
        return {number for item in value for number in report_numbers(item)}
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {float(value)}
    if isinstance(value, str):
        return set(literal_amounts(SOURCE_ID.sub("", value)))
    return set()


def audit_rollout_consistency(rationale, allocations, index, verdict):
    clean = re.sub(r"\[[^\]]*\]", "", rationale)
    if not allocations:
        return
    for sentence in re.split(r"(?<=[.!?])\s+", clean):
        if re.search(r"\b(?:if|unless|until)\b", sentence, re.I):
            continue
        for match in ROLLOUT_HOLD.finditer(sentence):
            ad = next(value for value in match.groups() if value is not None)
            tail = sentence[match.end():]
            if re.search(r"\bsolely because\b", tail, re.I) and not re.search(r"hold (?:the )?(?:funded )?launch", clean, re.I):
                continue
            scopes = {item["scope"]["scope_id"] for item in allocations if item["ad_variant_id"] == ad}
            if not scopes:
                continue
            stated = {identifier for identifier in sources_in(sentence) if identifier.startswith("scope_")}
            if stated and not scopes & stated:
                continue
            funded_locations = {index.records.get(scope, {}).get("region") for scope in scopes}
            case_ids = {index.records.get(scope, {}).get("case_id") for scope in scopes} - {None}
            other_locations = {record["region"] for record in index.records.values()
                               if record.get("case_id") in case_ids and record.get("region")}
            def names_location(location):
                aliases = {location, re.sub(r" City$", "", location)}
                return any(re.search(r"\b(?:in|for) " + re.escape(alias) + r"\b", tail, re.I) for alias in aliases)
            named_locations = {location for location in other_locations if names_location(location)}
            if named_locations and not funded_locations & named_locations:
                continue
            verdict.flag("Decision", "FAIL", "allocation_rationale_conflict",
                         f"Allocation funds {ad} while the shipped rationale directs the client to hold that rollout")


def audit_reasoning(request, row, baseline, tools, index, media, cites, retrieved, limits, verdict):
    rationale = row["rationale"]
    baseline_text = baseline["rationale"]
    if not rationale.strip():
        verdict.flag("Reasoning", "FAIL", "empty_rationale", "No rationale explaining the recommendation")
    audit_rollout_consistency(rationale, row["allocations_json"], index, verdict)
    request_sources = sources_in(request.question)
    statements = re.split(r"(?<=[.!?])\s+", re.sub(r"\[[^\]]*\]", "", rationale))
    for identifier in sorted(sources_in(rationale) - cites - {request.case_id}):
        # An inline record can be directly traceable even if omitted from the
        # structured list. An unsupported reference fails the evidence axis.
        if identifier in retrieved:
            verdict.flag("Evidence", "WARN", "inline_only_source",
                         f"Retrieved {identifier} appears in rationale but is missing from evidence_refs_json")
        elif identifier in request_sources and all(
            GAP_MENTION.search(statement) or GAP_FRAGMENT.search(statement)
            for statement in statements if identifier in sources_in(statement)
        ):
            verdict.flag("Evidence", "WARN", "requested_reference_gap",
                         f"Requested {identifier} was disclosed as missing or unusable rather than cited as evidence")
        else:
            verdict.flag("Evidence", "FAIL", "unretrieved_claim_id", f"Rationale uses {identifier} without a case tool result")
    rationale_suffix = rationale[len(baseline_text):] if rationale.startswith(baseline_text) else rationale
    evidence_text = " ".join(str(value) for source in cites for value in index.records.get(source, {}).values())
    evidence_text += " " + " ".join(result["data"].get("campaign_brief", "") for tool, _, result in tools
                                    if tool == "get_brief")
    for match in UNVERIFIED_SOURCE.finditer(rationale_suffix):
        source_type = re.search(r"survey|focus group|interview", match[0], re.I)[0]
        claim = re.split(r"(?<=[.!?])\s+", rationale_suffix[match.start():], maxsplit=1)[0]
        claimed_values = set(literal_amounts(claim))
        matching_evidence = [
            sentence for sentence in re.split(r"(?<=[.!?])\s+|\n", request.question + "\n" + evidence_text)
            if source_type.casefold() in sentence.casefold()
        ]
        if not any(claimed_values <= set(literal_amounts(sentence)) for sentence in matching_evidence):
            verdict.flag("Reasoning", "FAIL", "invented_research", f"Rationale asserts {source_type} findings absent from the evidence")
    allowed = report_numbers([row["decision_metrics_json"], row["allocations_json"],
                              row["comparisons_json"], row["unallocated_budget_usd"], request.question,
                              request.budget_cents / 100, request.secondary_limit_pct, evidence_text,
                              [item["data"] for tool, _, item in tools if tool in ("get_brief", "get_comparison", "inspect_media")]])
    # Only amounts and percentages are checked mechanically here. Dates, timestamps,
    # rates computed from named counts, and qualitative claims are accounted for separately.
    novel = set()
    dollars, percentages = derived_values(request, row, index)
    for match in NUMBER.finditer(SOURCE_ID.sub("", rationale_suffix)):
        unit_values = dollars if "$" in match[0] else percentages
        if ("$" in match[0] or match[2]) and not any(
            abs(literal_amounts(match[0])[0] - n) <= 0.05 for n in allowed | unit_values
        ):
            novel.add(match[0].strip())
    if novel:
        verdict.flag("Reasoning", "WARN", "unreconciled_rationale_number",
                     "Check additional rationale values " + ", ".join(sorted(novel)))
    studied = [item for item in row["comparisons_json"] if item["status"] == "analyzed"]
    if studied and not any(item.get("isolated_change") for item in studied):
        for sentence in re.split(r"(?<=[.!?])\s+", rationale_suffix):
            if CAUSAL.search(sentence) and not NEGATED_CAUSAL.search(sentence) and re.search(
                r"\b(?:caption|opening|creative|wording|shot|headline|CTA)\b", sentence, re.I
            ):
                verdict.flag("Reasoning", "FAIL", "causal_overclaim", "Rationale credits a single creative change without an isolated trial")
                break
    proposals = [item for item in row["comparisons_json"] if item["status"] == "proposed"]
    if PROPOSAL_ASK.search(request.question) and not proposals and not re.search(r"\bonly if\b", request.question, re.I):
        verdict.flag("Reasoning", "WARN", "missing_test", "A follow-up was requested and no design shipped")
    for item in proposals:
        fixed = " ".join(item["held_fixed"]).lower()
        arms = [re.sub(r"\W+", " ", arm.lower()).strip() for arm in item["arms"]]
        if len(set(arms)) != len(arms):
            verdict.flag("Reasoning", "FAIL", "indistinct_arms", "Proposed arms do not identify distinct treatments")
        if "single" in request.question.casefold() and len(item["varied"]) > 1:
            verdict.flag("Reasoning", "FAIL", "bundled_test", "The request asks for a single edit but the proposal varies several")
        named_controls = re.search(r"Keep the currently approved cue, audience, placement, offer, destination, and CTA fixed", request.question, re.I)
        missing_controls = [word for word in ("audience", "placement", "offer", "destination", "cta")
                            if word not in fixed and word not in " ".join(item["varied"]).lower()]
        if named_controls and missing_controls:
            verdict.flag("Reasoning", "WARN", "test_controls", "Proposal does not explicitly preserve " + ", ".join(missing_controls))
        rule = str(item.get("decision_rule", "")).casefold()
        if not re.search(r"\b(?:lower|more|rais|improv|cost|outcomes|net value|confirmed)", rule):
            verdict.flag("Reasoning", "FAIL", "missing_switch_rule", "Proposal does not specify the primary switching criterion")
        if "estimated_cost_usd" not in item and not re.search(r"\b(?:price|quote|cost)\b", rationale, re.I):
            verdict.flag("Reasoning", "WARN", "unreported_missing_price", "Proposal has no test-specific cost and the rationale leaves it unexplained")
        design = " ".join([*item["arms"], *item["varied"]])
        if re.search(r"isolated first.flavor shot", request.question, re.I) and not (
            re.search(r"\b(?:shot|visual|frame|scene)\b", design, re.I)
            and re.search(r"\b(?:flavou?r|product|bar|shown alone|alongside)\b", design, re.I)
        ):
            verdict.flag("Reasoning", "FAIL", "wrong_test_variable", "The request asks to isolate the first flavor shot, but the shipped design changes copy")
    creative = row["creative_recommendations_json"]
    if creative:
        for item in creative:
            reference = item.get("source_id", "")
            element = item.get("element", "")
            ad = item.get("ad_variant_id")
            if re.search(r"\b(?:opening shot|product shot|visual|frame|video|footage|scene)\b", element, re.I) and (
                reference == ad and not any(item.get("reference", "").casefold() in " ".join(obs.get("on_screen_text", [])).casefold()
                                           for obs in media.get(ad, []))
            ):
                verdict.flag("Reasoning", "WARN", "visual_reference_is_copy",
                             f"{ad} visual edit cites catalog copy rather than a matching served frame")
    # A requirement whose value can be read directly from a signed note.
    for pair, limit in limits.items():
        if not any(metric_pair(item) == pair for item in row["allocations_json"]):
            continue
        if match := re.search(r"only cleared render.{0,100}\btop (\d+)%", limit["reason"] or "", re.I):
            shipped_text = rationale + " " + " ".join(item.get("proposed_change", "") for item in creative)
            if not re.search(r"\btop[\s-]*" + match[1] + r"\s*%", shipped_text, re.I):
                verdict.flag("Decision", "FAIL", "omitted_signed_crop",
                             f"Funded {pair[1]} without specifying the signed top-{match[1]}% crop in {limit['limit_id']}")
        if re.search(r"needs the written anchoring safety headline and model-check caption", limit["reason"] or "", re.I):
            shipped_text = rationale + " " + " ".join(item.get("proposed_change", "") for item in creative)
            if not (re.search(r"anchoring.{0,45}(?:headline|safer)|safety headline", shipped_text, re.I)
                    and re.search(r"model.check.{0,30}caption|caption.{0,30}model.check", shipped_text, re.I)):
                verdict.flag("Decision", "FAIL", "omitted_signed_artwork_conditions",
                             f"Funded {pair[1]} without identifying the served headline and required model-check caption from {limit['limit_id']}")
    verdict.stats.update(proposals=len(proposals), missing_price=sum("estimated_cost_usd" not in item for item in proposals),
                         creative=len(creative))


def evaluate(request, raw_row, trace, raw_baseline, index):
    verdict = Verdict(request.case_id)
    try:
        row, baseline = parse_row(raw_row), parse_row(raw_baseline)
        if trace.get("request", {}).get("case_id") != request.case_id or trace["request"]["as_of"] != request.as_of.isoformat():
            verdict.flag("Evidence", "FAIL", "wrong_trace", "Trace does not match the case ID and cutoff")
        metrics = list(metric_objects(trace))
        allocations = [Allocation(*metric_pair(item), to_cents(item["allocation_usd"])) for item in row["allocations_json"]]
        plan = Plan(allocations, to_cents(row["unallocated_budget_usd"]), metrics, row["comparisons_json"],
                    row["creative_recommendations_json"], row["evidence_refs_json"], row["rationale"], [])
        with closing(open_snapshot(index.directory)) as connection:
            groups, scopes, limits = read_snapshot(connection, request)
        tools = tool_payloads(trace)
        artwork = trace.get("m6_artwork")
        if artwork is not None:
            reconstructed = artwork_from_trace(trace)
            for ad in sorted({item.ad_id for item in metrics}):
                catalog = index.records.get(ad, {})
                if "\n" in (catalog.get("media_path") or ""):
                    reconstructed.extend(reviewed_gallery(catalog, index.directory))
            if reconstructed != artwork:
                verdict.flag("Evidence", "FAIL", "artwork_provenance", "Clearance evidence does not match the preserved case observations")
        cites, retrieved, media = audit_evidence(request, row, tools, baseline, groups, scopes, limits, index, verdict)
        if sorted(row["decision_metrics_json"], key=metric_pair) != sorted(
                (csv_metric(request, metric) for metric in metrics), key=metric_pair):
            verdict.flag("Reasoning", "FAIL", "csv_metric_mismatch", "Shipped metrics differ from exact independently verified metric inputs")
        for item in plan.allocations:
            if item.cents is None or type(item.cents) is not int or item.cents <= 0:
                raise ValueError("Allocation must be a positive currency amount")
        null_scopes = {scope for scope, cap in scopes.items() if cap is None}
        verdict.stats.update(a1_scopes=len(null_scopes), a1_cents=sum(
            item.cents for item in plan.allocations if item.scope_id in null_scopes),
            a1_pairs=[f"{item.scope_id}/{item.ad_id}" for item in plan.allocations if item.scope_id in null_scopes])
        if null_scopes:
            verdict.steps.append(f"A1 {len(null_scopes)} null scopes, ${verdict.stats['a1_cents'] / 100:,.2f} funded")
        if plan.unallocated_cents is None or plan.unallocated_cents < 0 or (
                sum(item.cents for item in allocations) + plan.unallocated_cents != request.budget_cents):
            verdict.flag("Decision", "FAIL", "budget_balance", "Rollout amounts and unallocated balance do not reconcile")
        verified = verify_independent(request, plan, index.directory,
                                      observed_source_ids=retrieved | cite_ids(baseline["evidence_refs_json"]),
                                      artwork=artwork)
        verdict.stats["evidence_coverage"] = verified.coverage
        for error in verified.errors:
            first = error.casefold()
            if first.startswith("creative clearance prohibits"):
                code = "funds_blocked_ad" if first.endswith(": blocked") else "funds_unverified_ad"
                verdict.flag("Decision", "FAIL", code, error)
                continue
            if any(value in first for value in ("citation", "missing effective limit", "uncited", "unavailable at the cutoff")):
                axis = "Evidence"
            elif first.startswith("(") or any(value in first for value in ("creative", "comparison", "proposed test", "metric pairs")):
                axis = "Reasoning"
            else:
                axis = "Decision"
            verdict.flag(axis, "FAIL", "independent_recompute", error)
        for warning in verified.warnings:
            verdict.flag("Decision", "WARN", "independent_coverage", warning)
        audit_reasoning(request, row, baseline, tools, index, media, cites, retrieved, limits, verdict)
        unknown = [item for item in trace.get("m6_eligibility", []) if item.get("mandatory") and item["status"] == "unknown"]
        if unknown:
            verdict.flag("Decision", "WARN", "mandatory_clearance_unknown",
                         f"Withheld {len(unknown)} candidate(s) pending mandatory clearance")
        if trace.get("used_baseline"):
            verdict.flag("Reasoning", "WARN", "baseline_fallback", "The shipped row is the M3 fallback after an unsuccessful repair")
    except (TypeError, ValueError, KeyError, AttributeError, ArithmeticError) as exc:
        verdict.flag("Decision", "FAIL", "invalid_record", f"Unable to evaluate malformed row or trace ({exc})")
    return verdict
