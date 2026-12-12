"""Typed templates for binding budget directives and limit-note provenance."""

import re
from datetime import date

from .db import to_cents
from .models import BookingRules, Constraint, ConstraintKind as Kind, Request

DOLLARS = r"\$\s*(\d[\d,]*(?:\.\d{1,2})?)"
NUMBER = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
NUMBER_WORDS = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))
NOT_CURRENT = re.compile(
    r"not approved for the current booking|preliminary [^.]*superseded by the signed|"
    r"the signed quote supersedes it", re.I,
)
NEXT_RELEASE = re.compile(
    r"^\s*(?:the )?next(?:[- ]cycle\b| release\b| allocation window\b| booking proposal\b|"
    r" roster refresh\b| flight\b| review\b| week\b)",
    re.I,
)


def money(raw: str) -> int:
    return to_cents(raw.replace(",", ""))


def number(raw: str) -> int:
    return int(raw) if raw.isdigit() else NUMBER_WORDS[raw.lower()]


def sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+(?=[A-Z“])", text) if part.strip()]


def parse_question(request: Request) -> list[Constraint]:
    result = []
    for sentence in sentences(request.question):
        def emit(kind: Kind, **params) -> None:
            result.append(Constraint(kind, params, "question", request.case_id, sentence,
                                     "explicit", "template"))

        count = re.search(
            rf"\b(?:use|book|fund|choose|allocate to|reserve)\s+(?:at most|only|just|no more than)"
            rf"\s+{NUMBER}\b(?!\s+(?:misroute|failure|uninstall))", sentence, re.I,
        )
        if count:
            emit(Kind.AT_MOST_N_ALLOCATIONS, count=number(count[1]))
        block = re.search(rf"\bone more\s+{DOLLARS}\s+block\b", sentence, re.I)
        if block:
            emit(Kind.AT_MOST_N_ALLOCATIONS, count=1)
            emit(Kind.FULL_BUDGET_ALTERNATIVES, amount_cents=money(block[1]))
        if re.search(r"\bfull[- ]budget alternatives\b", sentence, re.I):
            emit(Kind.FULL_BUDGET_ALTERNATIVES)
        if re.search(r"\bno partial (?:blocks?|bookings?|placements?)\b|"
                     r"\b(?:complete|whole) block at its signed amount\b|"
                     r"\bdo not prorate (?:the )?blocks?\b", sentence, re.I):
            emit(Kind.INDIVISIBLE_BLOCK)

        minimum = re.search(
            rf"\b(?:at least|minimum(?: of)?)\s+{NUMBER}\s+"
            r"(?:settled|confirmed)\s+(?:qualifying\s+)?(?:outcomes?|results?)\b", sentence, re.I,
        )
        if minimum:
            emit(Kind.MIN_CONFIRMED_OUTCOMES, count=number(minimum[1]))
        floor = re.search(r"\bround(?:ing)?(?: the projected count)? down\b", sentence, re.I)
        projected_minimum = re.search(
            rf"\b(?:at least|minimum(?: of)?)\s+{NUMBER}\s+(?:projected|whole projected)"
            r"\s+(?:qualifying\s+)?(?:outcomes?|orders?|results?)\b", sentence, re.I,
        )
        if projected_minimum:
            emit(Kind.PROJECTION_FLOOR, minimum=number(projected_minimum[1]))
        elif floor:
            emit(Kind.PROJECTION_FLOOR)
        if re.search(r"\b(?:leave|keep)\b[^.!?]*\bunallocated\b[^.!?]*"
                     r"\b(?:positive net value|positive net contribution)\b", sentence, re.I):
            emit(Kind.POSITIVE_NET_VALUE)

        reserve = re.search(
            rf"\b(?:hold back|set aside|ring[- ]fence|reserve|keep|leave)\s+(?:at least\s+)?{DOLLARS}"
            r"(?:\s+of (?:the )?budget)?(?=\s+(?:as\s+)?(?:unspent|unallocated|uncommitted|"
            r"in reserve|aside|for)\b|[.!?]|$)", sentence, re.I,
        )
        if reserve and not re.search(r"\breserve\b[^.]*\b(?:of media per arm|for each arm)\b",
                                     sentence, re.I):
            emit(Kind.RESERVE, amount_cents=money(reserve[1]))

        signed = re.search(
            r"\bsigned contribution terms published and effective on (\d{4}-\d{2}-\d{2})\s+are\b",
            sentence, re.I,
        )
        if signed:
            for term in re.finditer(rf"{DOLLARS}(?:\s+per qualifying \w+)?\s+for\s+(ad_\d+)\b",
                                    sentence[signed.end():], re.I):
                emit(
                    Kind.PER_AD_VALUE_OVERRIDE, ad_id=term[2].lower(), value_cents=money(term[1]),
                    before_incentive=bool(re.search(r"before (?:the )?per-order incentive", sentence, re.I)),
                    effective_on=date.fromisoformat(signed[1]).isoformat(),
                )
        secondary = re.search(
            r"\bthe audited rate must be at least (\d+(?:\.\d+)?)%", sentence, re.I,
        )
        if secondary:
            emit(Kind.SECONDARY_FLOOR, limit_pct=secondary[1])
        if re.search(r"\brequire zero live-mode misroutes\b", sentence, re.I):
            emit(Kind.ADDITIONAL_SECONDARY_LIMIT, metric="live_mode_misrouting_rate", max_count=0)
        cap = re.search(
            rf"\bThe shared cap published and effective on (\d{{4}}-\d{{2}}-\d{{2}}) (?:was|is) {DOLLARS}",
            sentence, re.I,
        )
        if cap:
            targets = re.search(r"The shared cap covers ([^.]+?) together", request.question, re.I)
            if targets:
                emit(Kind.SHARED_SPEND_CAP, ad_ids=re.findall(r"\bad_\d+\b", targets[1]),
                     effective_on=cap[1], amount_cents=money(cap[2]))
        if re.search(r"\bworst[- ]case rate\b", sentence, re.I):
            cohort = re.search(
                rf"fixed {NUMBER}-[\w-]+ cohort:\s*{NUMBER} (?:have been|are) adjudicated "
                rf"and {NUMBER} (?:is|are) unresolved", request.question, re.I,
            )
            known = re.search(rf"(?:audit handoff records|known count is) {NUMBER}", request.question, re.I)
            premise = re.search(
                r"each unresolved(?: [\w-]+)? can add at most one\b", request.question, re.I,
            )
            if cohort and known and premise:
                denominator, adjudicated, unresolved = map(number, cohort.groups())
                numerator = number(known[1])
                if denominator > 0 and 0 <= numerator <= adjudicated and adjudicated + unresolved == denominator:
                    emit(Kind.SECONDARY_BOUND, metric=request.secondary_metric, denominator=denominator,
                         adjudicated=adjudicated, unresolved=unresolved, numerator=numerator)
    if portfolio := parse_fixed_portfolio(request):
        result.append(portfolio)
    return result


def parse_fixed_portfolio(request: Request) -> Constraint | None:
    question = request.question
    if "booking options and projected counts are fixed and cannot be prorated" not in question.lower():
        return None
    options = []
    for sentence in sentences(question):
        match = re.fullmatch(
            rf"([^:]+): spend {DOLLARS} on (ad_\d+) in ([^.!?]+?) for (\d+) qualifying orders "
            r"from (\d+) installs with (\d+) expected uninstalls?\.",
            sentence, re.I,
        )
        if match:
            options.append({"name": match[1], "legs": [{
                "amount_cents": money(match[2]), "ad_id": match[3], "region": match[4],
                "outcomes": int(match[5]), "denominator": int(match[6]), "numerator": int(match[7]),
            }]})
    bundle = re.search(
        rf"Two-market bundle: spend {DOLLARS} on ([^.!?]+?) (ad_\d+) for (\d+) qualifying orders "
        rf"and {DOLLARS} on ([^.!?]+?) (ad_\d+) for (\d+)\. "
        r"The bundle projects (\d+) uninstalls? from (\d+) ([^.!?]+?) installs and "
        r"(\d+)(?: uninstalls?)? from (\d+) ([^.!?]+?) installs\.", question, re.I,
    )
    combined = re.search(r"Apply the (\d+(?:\.\d+)?)% secondary limit to the rollout", question, re.I)
    if not bundle or not combined or len(options) != 2:
        return None
    options.append({"name": "Two-market bundle", "legs": [
        {"amount_cents": money(bundle[1]), "region": bundle[2], "ad_id": bundle[3],
         "outcomes": int(bundle[4]), "numerator": int(bundle[9]), "denominator": int(bundle[10])},
        {"amount_cents": money(bundle[5]), "region": bundle[6], "ad_id": bundle[7],
         "outcomes": int(bundle[8]), "numerator": int(bundle[12]), "denominator": int(bundle[13])},
    ]})
    market = re.search(r"a (\d+(?:\.\d+)?)% uninstall cap in every funded market", question, re.I)
    span = question[max(0, question.lower().find("the signed media plan")):combined.end()]
    return Constraint(
        Kind.FIXED_PORTFOLIO, {"options": options, "combined_limit": combined[1],
                               "market_limit": market[1] if market else None},
        "question", request.case_id, span, "explicit", "template",
    )


def parse_limit_note(row) -> list[Constraint]:
    reason = row["reason"]
    target = {"scope_id": row["scope_id"], "ad_id": row["ad_id"]}

    def note(kind: Kind, **params) -> Constraint:
        return Constraint(kind, {**target, **params}, "limit_note", row["limit_id"],
                          reason, "explicit", "template")

    if NOT_CURRENT.search(reason):
        why = "superseded" if re.search(r"supersed", reason, re.I) else "not_approved"
        return [note(Kind.NOT_CURRENT, reason=why)]
    if future := NEXT_RELEASE.search(reason):
        family = "next_release" if "release" in future[0].lower() else "later_booking"
        return [note(Kind.FUTURE_WINDOW, reason=family)]
    if block := re.search(rf"\bsigned indivisible booking[^:]*:\s*{DOLLARS}\s+total\b", reason, re.I):
        return [note(Kind.INDIVISIBLE_BLOCK, amount_cents=money(block[1]))]
    if finance := re.search(
        rf"\bsigned account finance terms for this full\s+{DOLLARS}\s+booking\.\s*"
        rf"contribution is\s+{DOLLARS}\s+per qualifying \w+", reason, re.I,
    ):
        return [
            note(Kind.INDIVISIBLE_BLOCK, amount_cents=money(finance[1])),
            note(Kind.PER_AD_VALUE_OVERRIDE, value_cents=money(finance[2]),
                 before_incentive=bool(re.search(r"\bbefore the per-order incentive\b", reason, re.I))),
        ]
    if row["remaining_capacity"] is not None or re.match(
        r"provisional allocation before review of|updated operations approval", reason, re.I,
    ):
        return [note(Kind.OPERATIONAL_CAPACITY, remaining_capacity=row["remaining_capacity"])]
    if re.match(r"approved local backup capacity\b", reason, re.I):
        return [note(Kind.BACKUP_CAPACITY)]
    if re.search(
        r"\b(?:media floor|setup (?:is|fee|charge)|assigned users per arm|"
        r"per arm|audience roster had not been deduplicated|readout setup)\b", reason, re.I,
    ):
        return [note(Kind.TEST_SPEC)]
    if re.match(
        r"(?:current (?:approved ceiling|signed spend clearance)|signed (?:placement clearance|"
        r"northeast rollout clearance)|placement approval|earlier provisional allocation limit|"
        r"provisional clearance|revised placement clearance|the available stock supports|"
        r"the dealer (?:can support|on this route has)|boston operations cleared)\b", reason, re.I,
    ):
        return [note(Kind.CAP_ONLY)]
    if re.search(
        r"\b(?:creative|artwork|placement|handoff|caption|inventory|photo|layout|cover|"
        r"gallery|tile|talent|lear[n] more|account review|mock-up|working draft|quote was for|"
        r"calendar|pickup brief|initial order|first order|initial request|graphic cut)\b", reason, re.I,
    ):
        return [note(Kind.CREATIVE_RESTRICTION)]
    return []


def booking_rules(
    request: Request, pairs: set[tuple[str, str]], directives: list[Constraint],
) -> BookingRules:
    maximums = [item.params["count"] for item in directives if item.kind == Kind.AT_MOST_N_ALLOCATIONS]
    reserves = [item.params["amount_cents"] for item in directives if item.kind == Kind.RESERVE]
    full = [item for item in directives if item.kind == Kind.FULL_BUDGET_ALTERNATIVES]
    projections = [item for item in directives if item.kind == Kind.PROJECTION_FLOOR]
    blocks = [item for item in directives if item.kind == Kind.INDIVISIBLE_BLOCK]
    fixed = {
        (item.params["scope_id"], item.params["ad_id"]): item.params["amount_cents"]
        for item in blocks if item.source == "limit_note"
    }
    if full:
        maximums.append(1)
        price = min(item.params.get("amount_cents", request.budget_cents) for item in full)
        for pair in pairs:
            if pair not in fixed:
                fixed[pair] = price
    shared = current_shared_cap(request, directives)
    return BookingRules(
        max_allocations=min(maximums, default=None),
        reserve_cents=max(reserves, default=0),
        fixed_prices=fixed,
        blocks_only=bool(full or any(item.source == "question" for item in blocks)),
        round_projection=bool(projections),
        min_projected=max((item.params.get("minimum", 0) for item in projections), default=0),
        shared_ad_ids=frozenset(shared.params["ad_ids"]) if shared else frozenset(),
        shared_cap_cents=shared.params["amount_cents"] if shared else None,
    )


def current_shared_cap(request: Request, directives: list[Constraint]) -> Constraint | None:
    return max(
        (item for item in directives if item.kind == Kind.SHARED_SPEND_CAP
         and item.params["effective_on"] <= request.as_of.isoformat()),
        key=lambda item: (item.params["effective_on"], -item.params["amount_cents"]),
        default=None,
    )


def value_override(
    pair: tuple[str, str], directives: list[Constraint], cutoff: date,
) -> Constraint | None:
    value_terms = [
        item for item in directives if item.kind == Kind.PER_AD_VALUE_OVERRIDE
        and item.params["ad_id"] == pair[1]
        and item.params.get("scope_id", pair[0]) == pair[0]
        and item.params.get("effective_on", "") <= cutoff.isoformat()
    ]
    return max(
        value_terms,
        key=lambda item: (item.source == "limit_note", item.params.get("effective_on", "")),
        default=None,
    )
