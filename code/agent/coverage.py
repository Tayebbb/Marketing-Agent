"""Report parsed directives and reviewed context, with verbatim source text."""

import re
from collections import Counter
from dataclasses import asdict

from .constraints import parse_limit_note, parse_question, sentences
from .models import ConstraintKind as Kind, Request

RULE_LIKE = re.compile(
    r"\bat least\b|\bat most\b|\bonly\b|\brequir\w*\b|\breserv\w*\b|\bbook\w*\b|"
    r"\$|%|\bdo not\b|\bunless\b|\bif\b|\bmust\b|\bnever\b|\bno partial\b|\bround(?:ing)?\b",
    re.I,
)
# These families are kept separate from the binding directives. They describe the
# provided outcome/budget or request a later comparison, creative inspection, or readout.
REVIEW_FAMILIES = {
    "outcome_definition": (
        r"^(?:count|credit|only (?:confirmed|eligible)|billing will credit|a first app order counts)\b",
        r"^give the ad credit only\b",
        r"^divide audited (?:QR sessions|bookings)\b",
        r"^(?:the (?:practice-organization |booking )?audit includes|this booking audit includes)\b",
        r"^(?:the general and finance guides each count only|for the booked ad, count)\b",
    ),
    "request_budget_or_booking_context": (
        r"^can we commit the last \$", r"^the client (?:has \$|needs .+ before the booking deadline)",
        r"^where should the next \$", r"^which creative earns the next \$.*\bcaps\b",
        r"^how should we split \$", r"^(?:IKEA|Barnes & Noble) has \$",
        r"^reserve the supported rollout in New York City and Chicago first\b",
        r"^(?:find the delivery those requests came from|put together the New York and Chicago allocation)\b",
        r"^(?:then book the slot|store ops needs a Seattle Starbucks booking|Cadbury can still book ads)\b",
        r"^then split the? ?\$",
        r"^(?:approve the Dallas|price the bookings independently)\b",
        r"^(?:a regional buyer can keep the Fold8 creative|decide which version earns the next California booking)\b",
        r"^(?:give the buyer the order|reserve the new inventory|check which area B audience)\b",
        r"^(?:the Red Bull retailer will take part|show the order in which you would place|give both city bookings)\b",
        r"^(?:Renault's dealer review|show the share of that ad's observed order starts)\b",
        r"^(?:compare its cancellations|apply the operator|Bose finance wants the Coastal Collection reservations)\b",
        r"^(?:commit only to the strongest eligible placements|show which Texas delivery|Cursor wants a Northeast and West Coast booking)\b",
        r"^(?:the Hyderabad Flipkart buyer wants to borrow|use the two signed ad limits)\b",
        r"^(?:first book the current Copilot ad|finance wants the Northeast Copilot rollout fully booked)\b",
        r"^(?:Seattle needs one version|Stripe must commit today|Stripe needs one US Eastern|Starbucks needs to turn one Seattle)\b",
        r"^(?:the Dallas.+team has competing activation windows|which of the two fixed reservations|check the booked amounts)\b",
        r"^(?:Samsung can take one|Greater London Renault dealers have room for one|Nike wants to maximize contribution from one)\b",
        r"^(?:the California Nike team has reserved one|the Atlanta grocery team now needs a booking)\b",
        r"^(?:which signed booking supports|which signed block should it reserve|choose one of the two current fixed media bookings)\b",
        r"^(?:compare the two signed reservations|compare the signed whole-order contribution|check the failure ceiling and compare)\b",
        r"^use the signed booking windows to estimate\b",
        r"^(?:use the settled historical secondary rate|which Postman guide ad can we reserve|check the practice-organization audit)\b",
        r"^(?:reserve the ad that buys attended Token Spend Management demos|sales signed off on a minimum share)\b",
        r"^(?:use its latest published snapshot|if the latest audit is pending, defer that ad|use the current source audit)\b",
        r"^(?:using only today.s evidence|commit the dollars that can be backed now|use the reviewed rejection counts)\b",
        r"^(?:approve the next IKEA bookings|before releasing the US Eastern Stripe budget)\b",
        r"^(?:build tomorrow.s Starbucks rollout)\b",
    ),
    "reporting_or_sensitivity": (
        r"^(?:turn the confirmed gift claims|give billing the combined historical|translate the two funded dealers)\b",
        r"^(?:use the stated retained-order value|show the dollar impact|give their cost per verified workflow)\b",
        r"^(?:then calculate the rate if|for each booked cohort, test whether|commit the current budget by market)\b",
        r"^state the planned counts and which option you would book\b",
    ),
    "comparison_or_test_m3": (
        r"^(?:a useful comparison requires|give the current rollout allocation and recommend a comparison)\b",
        r"^(?:account note: recommend a follow-up creative test|recommend an? (?:text-only )?A/B test)\b",
        r"^(?:say how to revise the comparison|if needed, propose one way|choose the larger sample if both fit)\b",
        r"^(?:use the completed comparison|reconcile the assignment audit|reconcile the served cut)\b",
        r"^(?:does the new line improve verified completion|use the Nashik receipt pilot)\b",
        r"^(?:finance wants to reserve the Northeast Ramp follow-up|use the current signed quote, with the setup)\b",
        r"^(?:after reserving the eligible London|divide the \$.* using the completed Boston comparison)\b",
        r"^(?:explain why the pending Seattle|decide which still to use|propose an approved delivery-message test)\b",
        r"^(?:the release-notes team can reserve an experiment|then sketch the two-arm)\b",
    ),
    "creative_or_media_review": (
        r"^(?:placement approval requires the shipped creative|check the signed storefront artwork clearance)\b",
        r"^(?:which paid unit would you put into the reserved placement|say what visual cue must survive)\b",
        r"^(?:check the actual product image|compare what the two delivered cuts|use its signed creative and destination)\b",
        r"^(?:which existing version can we book|which version is bookable|with the Mumbai slot)\b",
        r"^(?:check the signed render|identify the matching image|if the placement is blocked)\b",
        r"^(?:confirm which current version meets the signed placement note|suggest one wording change)\b",
        r"^(?:we need to book the Renault dealer-calendar placement|which one can be reserved)\b",
        r"^(?:the creative team can ship a signed placement crop|the storefront image must run in full|no alternate artwork)\b",
        r"^(?:California has one Air Monarch IV placement|the Northeast Lovable account must reserve one workspace creative)\b",
        r"^(?:the Northeast Cursor account is choosing|Boston.s cheaper Starbucks video is on the booking list)\b",
    ),
}

DIRECTIVE_CONTEXT = {
    Kind.PER_AD_VALUE_OVERRIDE: (
        r"^(?:use the signed contribution per qualifying order|use the signed contribution terms for each ad|"
        r"use the signed basket contribution)\b"
    ),
    Kind.FULL_BUDGET_ALTERNATIVES: (
        r"^(?:use the signed contribution per qualifying order before incentives|"
        r"use the signed contribution terms for each ad|use the signed basket contribution)\b"
    ),
    Kind.SHARED_SPEND_CAP: r"^the shared cap covers ad_\d+\b",
    Kind.FIXED_PORTFOLIO: (
        r"^(?:the signed media plan|Seattle video:|Boston text:|Two-market bundle:|the bundle\b|"
        r"buy each option at most once|the booking options|apply the \d+% secondary limit to the rollout|"
        r"the signed plan uses the account-wide|there is also a \d+% uninstall cap)"
    ),
    Kind.ADDITIONAL_SECONDARY_LIMIT: (
        r"^(?:require a clean live-mode audit|the first-attempt floor and the zero-misroute|"
        r"spend only if both safety checks pass)\b"
    ),
    Kind.SECONDARY_BOUND: r"^the reconciler confirmed that each unresolved checkout\b",
}


def review_context(sentence: str, kinds: set[Kind]) -> str | None:
    for kind, pattern in DIRECTIVE_CONTEXT.items():
        if kind in kinds and re.search(pattern, sentence, re.I):
            return f"context_for_{kind.value}"
    for family, patterns in REVIEW_FAMILIES.items():
        if any(re.search(pattern, sentence, re.I) for pattern in patterns):
            return family
    return None


def build_coverage(requests: list[Request], limits) -> dict:
    questions = []
    notes = []
    unparsed = []
    question_counts = Counter()
    note_counts = Counter()
    review_counts = Counter()
    for request in requests:
        directives = parse_question(request)
        kinds = {item.kind for item in directives}
        question_counts.update(item.kind.value for item in directives)
        questions.extend({
            "source_id": request.case_id, "text": item.span,
            "parsed": [asdict(item)], "status": "parsed",
        } for item in directives)
        for sentence in sentences(request.question):
            if not RULE_LIKE.search(sentence) or any(sentence in item.span for item in directives):
                continue
            context = review_context(sentence, kinds)
            record = {"source_id": request.case_id, "text": sentence,
                      "status": "reviewed_context" if context else "unparsed", "review_family": context}
            questions.append(record)
            if context is None:
                unparsed.append({"source": "question", **record})
            else:
                review_counts[context] += 1
    for row in limits:
        directives = parse_limit_note(row)
        note_counts.update(item.kind.value for item in directives)
        record = {
            "source_id": row["limit_id"], "text": row["reason"],
            "scope_id": row["scope_id"], "ad_id": row["ad_id"],
            "effective_on": row["effective_on"], "reported_on": row["reported_on"],
            "parsed": [asdict(item) for item in directives],
        }
        notes.append(record)
        if not directives:
            unparsed.append({"source": "limit_note", **record})
    return {
        "request_count": len(requests), "limit_note_count": len(notes),
        "question_directive_counts": dict(sorted(question_counts.items())),
        "limit_note_directive_counts": dict(sorted(note_counts.items())),
        "question_review_counts": dict(sorted(review_counts.items())),
        "unparsed_rule_like_count": len(unparsed), "unparsed": unparsed,
        "questions": questions, "limit_notes": notes,
    }
