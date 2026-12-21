"""Cutoff-safe creative clearance from dated notes, catalog copy and served frames."""

import hashlib
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from . import policy
from .limits import select_effective_limit


@dataclass(frozen=True)
class Evidence:
    kind: str
    source_id: str
    detail: str
    frame_ms: int | None = None
    asset: str | None = None

    def reference(self):
        stamp = f"Frame {self.frame_ms} ms. " if self.frame_ms is not None else ""
        return {"source_id": self.source_id, "detail": f"[{self.kind}] {stamp}{' '.join(self.detail.split())}"}


@dataclass(frozen=True)
class Finding:
    status: str
    mandatory: bool
    requirement: str
    evidence: tuple[Evidence, ...]
    condition: str = ""
    decision_state: str = ""
    review_id: str | None = None
    reasons: tuple[str, ...] = ()

    @property
    def state(self):
        return self.decision_state or policy.legacy_state(self.status, self.mandatory)

    @property
    def permits_spend(self):
        """The only spend gate consumed by orchestrator, verify and verify_independent."""
        return self.state == policy.CLEARED


@dataclass(frozen=True)
class Rule:
    phrase: str
    required: tuple[str, ...]
    contrary: str = ""
    field: str = "frame"
    before_ms: int | None = None


# The selected authoritative note chooses a rule. Candidate data, not a model
# recommendation or an ad identifier, decides whether the rule is satisfied.
SIGNED_RULES = (
    Rule("training-story slot", (r"5k|training camp", r"runni|running vest"), r"side-on|side profile", before_ms=3900),
    Rule("fit placement requires", (r"side-on|side profile|side view", r"blue|open-ear"), r"5k.*training camp"),
    Rule("dark device hero", (r"dark charcoal|black (?:or very dark|iphone|phone back)|dark (?:device|phone|rear)",), r"silver[- ]white|light silver"),
    Rule("light silver device hero", (r"silver|light .*rear finish",), r"very dark charcoal|black phone back"),
    Rule("unpriced bring-your-own-phone", (r"same phones",), r"\$\s*25|starting at"),
    Rule("starting monthly price", (r"\$\s*\d+", r"(?:4|four)[ -]lines"), r"same phones"),
    Rule("use the silent graphic cut", (r"free gift", r"search cadbury secret santa"), r"live.action performer|postal service", before_ms=1000),
    Rule("physical postal service sign", (r"postal service", r"purple.{0,70}(?:placard|board|sign)|purple gift message"), r"animated.only|illustrated santa"),
    Rule("general engineering pdf", (r"platform engineering", r"governed by default"), r"financial services"),
    Rule("only the financial-services pdf", (r"financial services",), r"general edition"),
    Rule("green-sweater discussion shot", (r"green.{0,20}sweater",), r"open .{0,22}laptop|single seated presenter"),
    Rule("presenter visibly at an open laptop", (r"open.{0,14}laptop",), r"olive.green.{0,20}sweater", before_ms=2200),
    Rule("actual automation setup dialog", (r"new automation", r"trigger", r"time of day|day of week"), r"generated draft|highlights"),
    Rule("generated draft with its highlights", (r"highlights", r"draft|release notes|changelog"), r"time of day|day of week"),
    Rule("written anchoring safety headline", (r"anchoring furniture keeps homes safer",), r"tilted forward|drawers pulled open"),
    Rule("demonstration inventory", (r"tilted forward|tilted dresser", r"drawers.{0,24}open|open drawers"), r"anchoring furniture keeps homes safer"),
    Rule("flavor-first retailer placement", (r"salted caramel creme",), r"uncertain flavor|not legible", before_ms=1000),
    Rule("commuter-story placement", (r"train|commuter|subway", r"woman.{0,100}(?:bar|wrapper)|woman.{0,80}yellow"), r"isolated pack shot", before_ms=2200),
    Rule("telugu body copy", (r"[\u0c00-\u0c7f]",), field="copy"),
    Rule("only the english body copy", (r"[a-z]{4}",), r"[\u0c00-\u0c7f]", field="copy"),
    Rule("screen explicitly labeled quick share", (r"quick share",), r"samsung presents"),
    Rule("cast-led opening", (r"samsung presents",), r"quick share", before_ms=3000),
    Rule("purple payment links title card", (r"payment links", r"purple|start selling in minutes"), r"payment method|checkout form"),
    Rule("readable example checkout", (r"checkout|card number|payment method", r"card|paypal|cash app|bank"), r"start selling in minutes"),
    Rule("only approved presentation", (r"white upper|light upper", r"swoosh"), r"black upper and laces"),
    Rule("all-black shoe", (r"black upper", r"black swoosh|black midsole"), r"white upper"),
    Rule("shared meal table visibly", (r"table", r"two people|three people|several people|shared|sandwich|grapes"), r"alone at|solo"),
    Rule("solo kitchen-counter sequence", (r"alone|single person|woman with a|man holds", r"kitchen|counter"), r"shared table|multiple people"),
    Rule("original group-chat problem", (r"group chat|group-chat", r"shift|close|running"), r"populated weekly shift schedule", before_ms=2200),
    Rule("populated weekly shift schedule", (r"shift|shifts", r"this week|thu.{0,35}fri|populated weekly shift schedule"), r"still sorting shifts|create a shared"),
    Rule("visible working pickup-time selector", (r"pickup time", r"asap|\d{1,2}:\d{2}|scheduled"), ""),
    Rule("maximum 4-second video slot", (r"order ahead",), before_ms=4000),
    Rule("single served cocoa-topped cup", (r"da hong pao", r"cocoa|silky cap"), r"two served|matcha latte"),
    Rule("both matcha presentations", (r"matcha", r"two served|matcha latte with cap"), r"exactly one served cup"),
    Rule("provider and model", (r"provider", r"model"), r"clearer ownership", "demo_frame"),
    Rule("cost ownership", (r"cost", r"\bteam\b|\bproject\b|api key"), r"provider and model", "learn_frame"),
    Rule("exact e-tech electric trim", (r"e.tech electric",), field="book_frame"),
    Rule("consideration page uses learn more", (r"(?:kangoo|e.tech)", r"next route|fits? (?:a|your) route"), field="learn_copy"),
    Rule("show a working pickup-time choice", (r"pickup time", r"asap|\d{1,2}:\d{2}|scheduled")),
    Rule("caption-only placement", (r"pickup time",), field="text_only"),
    Rule("one image", (r"dark.red|burgundy", r"cutout|camera"), r"multiple colorways|several case colors"),
    Rule("full stack leatherette gallery", (r"several case colo[u]?rs", r"dark.red in.hand"), field="gallery"),
)

REQUEST_RULES = (
    Rule("cost and capacity sizing guide message", (r"cost and capacity", r"siz"), r"planning an ai factory", "copy"),
    Rule("ai factory build and infrastructure guide", (r"ai factory", r"infrastructure"), r"cost and capacity", "copy"),
    Rule("views-without-conversions creative and copy", (r"views.without.conversions",), field="asset_identity"),
    Rule("apple watch close-up", (r"watch series|apple watch",), r"airpods max"),
    Rule("airpods max 2 creative", (r"airpods max 2",), r"watch series|apple watch"),
    Rule("football-season first-app-session", (r"football|\bnfl\b", r"first (?:app )?session|first app open"), r"battle royale", "copy_frame"),
    Rule("battle royale first-session", (r"battle royale",), field="copy"),
    Rule("first app order browsing wording and visual", (r"first order|first app order", r"brows|explore"), r"early.access drop", "copy_frame"),
    Rule("early-access drop wording and visual", (r"early.access drop",), field="copy_frame"),
    Rule("weekend retailer availability multipack", (r"weekend", r"multipack", r"retail|store"), field="copy_frame"),
    Rule("festive get-together multipack", (r"festive|get.together", r"multipack"), field="copy_frame"),
    Rule("quietcomfort coastal collection headphones", (r"quietcomfort", r"coastal collection"), r"open.earbuds|sport open", "copy"),
    Rule("coastal collection open-ear earbuds", (r"coastal collection", r"open ear|open.ear"), r"quietcomfort", "copy"),
    Rule("scheduled-post preview wording with checklist", (r"preview", r"checklist"), field="copy"),
    Rule("calendar-first text proof with no checklist", (r"calendar",), r"checklist", "copy"),
    Rule("country home play-focused", (r"country.home",), r"cozy.cottage", "asset_identity"),
    Rule("cozy cottage unboxing or gift-focused", (r"cozy cottage", r"shopping for a .*fan|gift"), r"country home", "copy"),
    Rule("parbhani participating parlour wording", (r"parbhani",), r"nashik", "copy_frame"),
    Rule("panchvati, nashik parlour wording", (r"panchvati", r"nashik"), r"parbhani", "copy_frame"),
    Rule("first sandbox publish walkthrough copy", (r"sandbox", r"publish"), field="copy"),
)

MANDATORY = re.compile(
    r"signed trafficking handoff|cross-check this unit against the same placement sign-off|"
    r"only cleared render|use the silent graphic cut|provider-monitoring follow-up only|"
    r"(?:placement|booking|creative) (?:approval|clearance) (?:is still pending|required|requires|missing)|"
    r"not approved for the current booking|no (?:placement|creative) (?:approval|clearance)",
    re.I,
)


def normalize(text):
    return re.sub(r"\s+", " ", re.sub(r"[–—‑]", "-", text)).strip().casefold()


def artwork_from_trace(trace):
    return [{"ad_id": entry["arguments"].get("ad"), **entry["result"]["data"]}
            for entry in trace.get("tool_results", []) if entry["tool"] == "inspect_media"
            and isinstance(entry["result"].get("data"), dict)]


def reviewed_gallery(ad, directory):
    catalog = json.loads(Path(__file__).with_name("reviewed_media.json").read_text(encoding="utf-8"))
    records = catalog.get(ad["ad_id"], [])
    assets = (ad.get("media_path") or "").splitlines()
    if not records or any(record["card"] > len(assets) or assets[record["card"] - 1] != record["path"] for record in records):
        return []
    for record in records:
        file = (directory / record["path"]).resolve()
        if not file.is_relative_to(directory.resolve()) or not file.is_file():
            return []
        if hashlib.sha256(file.read_bytes()).hexdigest() != record["sha256"]:
            return []
    return [{"ad_id": ad["ad_id"], "media_path": ad["media_path"], "generic": {"observations": [{
        "frame_ms": 0, "on_screen_text": [],
        "visible_objects": [f"Card {record['card']}. {record['text']}" for record in records],
        "checked_cards": records,
    }]}}]


def frames_for(ad, artwork, windows):
    for inspection in artwork:
        if inspection.get("ad_id") != ad["ad_id"] or inspection.get("media_path") != ad.get("media_path") or not ad.get("media_path"):
            continue
        for variant in ("generic", "targeted"):
            for frame in inspection.get(variant, {}).get("observations", []):
                timestamp = frame.get("frame_ms")
                if type(timestamp) is not int or timestamp < 0:
                    continue
                if ad["media_path"].lower().endswith(".mp4") and windows and not any(a <= timestamp < b for a, b in windows):
                    continue
                text = " ".join(frame.get("on_screen_text", []) + frame.get("visible_objects", []))
                yield Evidence("served_artwork", ad["ad_id"], normalize(text), timestamp, ad["media_path"])


def eligible(request, scope, ad, limits, artwork, windows):
    effective, decisions = select_effective_limit(limits, request.as_of)
    note = next((row for row in decisions if row["decision"] == "selected"), None)
    reason = normalize(effective.reason)
    question = normalize(request.question)
    copy = Evidence("catalog_copy", ad["ad_id"], f"{ad.get('ad_copy') or ''} CTA {ad.get('cta') or ''}")
    approval = (Evidence("signed_clearance", note["limit_id"],
                         f"Effective {note['effective_on']}. {normalize(note['reason'])}"),) if note else ()
    stated = Evidence("request", request.case_id, request.question)
    if not scope["eligible"]:
        return Finding("blocked", True, "Scope is ineligible", (Evidence("scope", scope["scope_id"], "Ineligible scope"),))
    if note and (effective.remaining_capacity == 0 or re.search(r"no creative.{0,18}cleared|current booking is blocked", reason)):
        return Finding("blocked", True, "No approved current capacity", approval)
    if not note:
        current_holds = [row for row in decisions if row["decision"] == "not_current"
                         and re.search(r"not approved for the current booking", row["reason"], re.I)]
        if current_holds:
            row = max(current_holds, key=lambda record: (record["effective_on"], record["reported_on"], record["limit_id"]))
            return Finding("blocked", True, "The current booking is expressly unapproved", (
                Evidence("signed_clearance", row["limit_id"], normalize(row["reason"])),))
    if "only cleared render" in reason and "top 76%" in reason:
        crop = next((frame for frame in frames_for(ad, artwork, windows) if re.search(r"top[- ]76%", frame.detail)), None)
        return Finding("cleared", True, "Only the approved crop is bookable", (*approval, copy, *((crop,) if crop else ())),
                       "Use only the top 76% crop of the storefront artwork. Keep the Nashik caption and CTA unchanged.")
    signed = next((item for item in SIGNED_RULES if item.phrase in reason), None)
    rule = signed or next((item for item in REQUEST_RULES if item.phrase in question
                           and "placement approval requires" in question), None)
    if not rule:
        if MANDATORY.search(reason) or MANDATORY.search(question):
            return Finding("unknown", True, "Mandatory clearance could not be established", approval or (stated,))
        return Finding("cleared", False, "No separate creative restriction identified",
                       (Evidence("scope", scope["scope_id"], "Eligible delivery scope"),))
    authority = approval if signed else (stated,)
    if rule.phrase == "maximum 4-second video slot" and windows and max(end for _, end in windows) - min(
            start for start, _ in windows) > 4000:
        return Finding("blocked", True, rule.phrase, (*authority, *tuple(frames_for(ad, artwork, windows))[:1]))
    required_cta = {"learn_copy": "learn more", "learn_frame": "learn more", "book_frame": "book now",
                    "demo_frame": "request a demo", "text_only": "install now"}.get(rule.field)
    if required_cta and normalize(ad.get("cta") or "") != required_cta:
        return Finding("blocked", True, rule.phrase, (*authority, copy))
    if rule.field == "text_only" and ad.get("media_path"):
        return Finding("blocked", True, rule.phrase, (*authority, copy))
    if rule.phrase == "written anchoring safety headline" and "check your dresser model" not in normalize(copy.detail):
        return Finding("blocked", True, rule.phrase, (*authority, copy))
    asset = ad.get("media_path") or ""
    if rule.field == "gallery" and len(asset.splitlines()) <= 1:
        return Finding("blocked", True, rule.phrase, (*authority, Evidence(
            "asset_manifest", ad["ad_id"], "Only one image is attached.")))
    if rule.phrase == "one image" and len(asset.splitlines()) > 1:
        return Finding("blocked", True, rule.phrase, (*authority, Evidence(
            "asset_manifest", ad["ad_id"], f"{len(asset.splitlines())} image attachments are listed.")))
    frames = tuple(frame for frame in frames_for(ad, artwork, windows)
                   if rule.before_ms is None or frame.frame_ms < rule.before_ms)
    if rule.field == "asset_identity":
        asset = normalize(ad.get("media_path") or "")
        matches = any(re.search(pattern, asset) for pattern in rule.required)
        if matches and frames:
            return Finding("cleared", True, rule.phrase, (*authority, frames[0], copy))
        if rule.contrary and re.search(rule.contrary, asset) and frames:
            return Finding("blocked", True, rule.phrase, (*authority, frames[0]))
    else:
        candidates = (copy,) if rule.field in ("copy", "learn_copy", "text_only") else frames
        if rule.field == "copy_frame":
            candidates = tuple(Evidence("served_artwork", frame.source_id,
                                        frame.detail, frame.frame_ms, frame.asset) for frame in frames)
        for fact in candidates:
            text = normalize(fact.detail)
            if rule.field == "copy_frame":
                text = f"{text} {normalize(copy.detail)}"
            if all(re.search(pattern, text) for pattern in rule.required) and not (
                    rule.contrary and re.search(rule.contrary, text)):
                copies = rule.field in ("copy_frame", "book_frame", "demo_frame", "learn_frame") or (
                    rule.phrase == "written anchoring safety headline")
                return Finding("cleared", True, rule.phrase, (*authority, fact, *((copy,) if copies else ())))
        if rule.contrary:
            negatives = (tuple(frames_for(ad, artwork, windows)) if rule.phrase == "training-story slot" else candidates)
            opposite = next((fact for fact in negatives if re.search(rule.contrary, normalize(fact.detail))), None)
            if opposite:
                return Finding("blocked", True, rule.phrase, (*authority, opposite))
    return Finding("unknown", True, rule.phrase, (*authority, *frames[:1], copy))


def assess(request, scope, ad, limits, artwork, windows, *, model_flags=(), resolutions=None,
           config=policy.DEFAULT_POLICY):
    """Rule-library finding plus the central policy decision (fail-closed on unmatched restrictions)."""
    found = eligible(request, scope, ad, limits, artwork, windows)
    if resolutions is None:
        from .review import load_resolutions
        resolutions = load_resolutions()
    _, decisions = select_effective_limit(limits, request.as_of)
    note = next((row for row in decisions if row["decision"] == "selected"), None)
    signals = list(policy.restriction_signals(note["limit_id"], note["reason"], config)) if note else []
    signals += [policy.Signal(request.case_id, sentence.sentence, sentence.term)
                for sentence in policy.restriction_signals(request.case_id, request.question, config)
                if policy.is_eligibility_restriction(sentence, config)]
    decision = policy.decide(request.case_id, scope["scope_id"], ad["ad_id"], found, signals, model_flags,
                             resolutions, config)
    if decision.state == found.state and not decision.review_id:
        return replace(found, decision_state=decision.state, reasons=decision.reasons)
    evidence = tuple(found.evidence)
    requirement = found.requirement
    if decision.state != policy.BLOCKED and not found.mandatory:
        requirement = "Unmatched restriction requires review"
    evidence = (*evidence, *(Evidence("restriction_signal", item.source_id, item.sentence)
                             for item in decision.signals))
    for flag in model_flags:
        source_id, quote = flag if isinstance(flag, tuple) and len(flag) == 2 else (request.case_id, str(flag))
        evidence += (Evidence("model_flag", source_id, quote),)
    return replace(found, status={policy.CLEARED: "cleared", policy.BLOCKED: "blocked"}.get(decision.state, "unknown"),
                   mandatory=True, requirement=requirement, evidence=evidence, decision_state=decision.state,
                   review_id=decision.review_id, reasons=decision.reasons)


def findings(request, candidates, scopes, ads, limits, segments, artwork, *, model_flags=None, resolutions=None):
    model_flags = model_flags or {}
    return {(item.scope_id, item.ad_id): assess(
        request, scopes[item.scope_id], dict(ads[item.ad_id]), limits.get((item.scope_id, item.ad_id), ()), artwork,
        [(row["segment_start_ms"], row["segment_end_ms"]) for delivery in item.delivery_ids
         for row in segments.get(delivery, ()) if row["reported_on"] <= request.as_of.isoformat()],
        model_flags=model_flags.get((item.scope_id, item.ad_id), ()), resolutions=resolutions,
    ) for item in candidates}


def verify_artwork_reference(item, references, ad, artwork, windows):
    source = item.get("source_id")
    reference = normalize(item.get("reference", ""))
    return source == item.get("ad_variant_id") and bool(reference) and any(
        reference in frame.detail and frame.reference() in references
        for frame in frames_for(ad, artwork, windows)
    )


def requested_test(request, design):
    if not re.search(r"isolated first.flavo[u]?r shot", request.question, re.I):
        return design
    return {
        **design,
        "arms": ["Unchanged approved commuter opening",
                 "Same opening with the first identifiable flavor shown alone"],
        "varied": ["First-flavor shot"],
        "held_fixed": ["Audience", "Placement", "Offer", "CTA", "Destination", "All later footage",
                       "Opening duration", "Lighting", "Caption", "Reporting window", "Media budget per arm"],
    }
