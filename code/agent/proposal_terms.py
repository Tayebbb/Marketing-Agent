"""Read explicit test terms without computing feasibility."""

import re
from dataclasses import dataclass, replace
from datetime import date

from .constraints import DOLLARS, NUMBER, money, number
from .models import Plan, Request

MONTHS = "January February March April May June July August September October November December".split()
DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|(?:{'|'.join(MONTHS)})\s+\d{{1,2}}(?:,\s+\d{{4}})?)"
PRICE = re.compile(rf"{DOLLARS}[-\s]*(?:of media\s*)?(?:for each arm|per[- ]arm)\b", re.I)
SETUP = re.compile(
    rf"(?:setup|settlement|one-time)\s*(?:fee|charge|is|of|cost|:)?\s*{DOLLARS}|"
    rf"{DOLLARS}\s*(?:once\b|(?:setup|settlement)\s+fee\b)", re.I,
)
START = re.compile(rf"(?:\bstart(?:s| on| date is)?|\btest slot is|\bbegins(?: on)?)\s+({DATE})\b", re.I)
DEADLINE = re.compile(
    rf"({DATE})\s+(?:result deadline|review deadline)|"
    rf"(?:result(?:s)? by|review is on|deadline is|settled by|readout by)\s+({DATE})\b|"
    rf"\bby the ({DATE}) readout\b", re.I,
)
REVIEW = re.compile(
    rf"(?:allow|takes?|needs?)\s+{NUMBER}\s+(?:more\s+)?(?:review |settlement )?days?"
    r"\s+(?:after delivery|to settle|for (?:review|settlement))", re.I,
)
TARGET = re.compile(
    rf"(?:must book|slot takes|needs|requires)\s+{NUMBER}\s+"
    r"(?:(?:distinct|unique|eligible|assigned)\s+)*(?:(?:eligible\s+)?(?:recipients|people|users)\b|per arm\b)",
    re.I,
)
DAILY = re.compile(
    rf"(?:deliver(?:s)?|assign(?:ed)?|room to assign)\s+{NUMBER}\s+per arm\s+(?:per|each) day", re.I,
)
DAILY_ASSIGNED = re.compile(rf"{NUMBER}\s+assigned per arm per day", re.I)
AVAILABLE = re.compile(
    rf"{NUMBER}\s+(?:available|approved unique users)\s+per arm(?:\s+in total)?", re.I,
)
SLOTS = re.compile(rf"\b(Standard|Accelerated) costs {DOLLARS}\s+total\b([^.]*)", re.I)

PROPOSAL = re.compile(
    r"\b(?:propose|recommend|design|draft|sketch|suggest|plan|give|outline|run|assess)\b"
    r"[^.!?]{0,100}\b(?:a/?b|test|comparison|experiment|clean next edit)\b|"
    r"\bwhat a/?b test\b|\btestable sentence\b|\b(?:a/?b design|test slot|opening[- ]shot test)\b|"
    r"\bwhat (?:would you|should we) test\b|\bbalance can buy\b|"
    r"\bcan .{0,120}\bhave a result by that review\b|\bdoes the next test need\b",
    re.I,
)
ANALYSIS = re.compile(
    r"\b(?:comparison|comparisons|a/?b|pilot|experiment|assignment|readout|test|tests|lift)\b", re.I,
)
TIMING_ASK = re.compile(r"\b(?:deadline|timeline|review date|result by|time to settle|settled by)\b", re.I)
CREATIVE_ASK = re.compile(
    r"\bopening[- ]shot\b|\btimestamp\b|\bcopy line\b|\btestable sentence\b|"
    r"\b(?:opening|first|second) (?:line|sentence)\b|\bsentence about verification\b|"
    r"\bverification-message test\b|\bopening-copy test\b|\bopening scene\b|"
    r"\b(?:suggest|recommend|propose|draft|design|edit|change|refresh)\b[^.!?]{0,60}\bcreative\b|"
    r"\bfollow-up creative test\b", re.I,
)
ZERO_FOLLOWUP = re.compile(
    r"follow-up creative test for (ad_\d+) only if the current cohort has a settled count of zero", re.I,
)


def deciding_pending(plan: Plan, rooms: dict[str, int]) -> bool:
    booked = {(item.scope_id, item.ad_id): item.cents for item in plan.allocations}
    remaining = rooms.copy()
    for (scope, _), amount in booked.items():
        if type(amount) is int and amount > 0:
            remaining[scope] = remaining.get(scope, 0) - amount
    filled = [(item.scope_id, item.score) for item in plan.metrics
              if (item.scope_id, item.ad_id) in booked and item.score is not None]
    for item in plan.metrics:
        if item.cap_cents <= 0 or item.secondary_bound is not None:
            continue
        has_room = remaining.get(item.scope_id, 0) > 0
        free = has_room and plan.unallocated_cents > 0
        if item.primary_status == "pending" and item.meets_limit is True and free:
            return True
        if item.secondary_status == "pending" and item.score is not None:
            if free or any(item.score > score and (has_room or scope == item.scope_id)
                           for scope, score in filled):
                return True
    return False


@dataclass(frozen=True)
class TestTerms:
    label: str | None = None
    source_id: str | None = None
    arms: int = 2
    media_cents: int | None = None
    setup_cents: int | None = None
    quoted_total_cents: int | None = None
    start: date | None = None
    deadline: date | None = None
    delivery_days: int | None = None
    review_days: int | None = None
    required_per_arm: int | None = None
    available_per_arm: int | None = None
    per_day_per_arm: int | None = None


def captured_int(pattern, text):
    found = pattern.search(text)
    return number(found[1]) if found else None


def captured_date(pattern, text, year):
    found = pattern.search(text)
    if not found:
        return None
    value = next(group for group in found.groups() if group)
    if value[0].isdigit():
        return date.fromisoformat(value)
    month, day, *explicit_year = value.replace(",", "").split()
    return date(int(explicit_year[0]) if explicit_year else year, MONTHS.index(month.title()) + 1, int(day))


def parse_test_terms(request: Request, selected_notes: list[tuple[str, str]]) -> list[TestTerms]:
    question = request.question
    year = request.as_of.year
    note_id, note = next(
        ((source, text) for source, text in selected_notes if
         (PRICE.search(text) or SLOTS.search(text) or START.search(text)) and not re.search(
             r"\bprovisional\b|\bnext[- ]cycle\b", text, re.I,
         )),
        (None, ""),
    )
    text = question + " " + note
    price = PRICE.search(question) or PRICE.search(note)
    fees = list(SETUP.finditer(question)) or list(SETUP.finditer(note))
    fee_named = re.search(r"\b(?:setup|settlement)\s+(?:fee|charge)\b|\bsetup and settlement\b", text, re.I)
    fee_zero = re.search(r"\b(?:no|without a) setup charge\b", text, re.I)
    arm_count = re.search(rf"\b{NUMBER}(?:-arm|\s+arms?)\b", question, re.I)
    terms = TestTerms(
        source_id=note_id, arms=number(arm_count[1]) if arm_count else 2,
        media_cents=money(price[1]) if price else None,
        setup_cents=sum(money(next(group for group in fee.groups() if group)) for fee in fees) if fees else (
            0 if fee_zero or not fee_named else None
        ),
        start=captured_date(START, text, year),
        deadline=captured_date(DEADLINE, question, year),
        delivery_days=captured_int(re.compile(rf"\b(?:deliver(?:y|s)?(?: takes| lasts)?|run(?:s)? for)\s+{NUMBER}\s+days?\b", re.I), text),
        review_days=captured_int(REVIEW, text), required_per_arm=captured_int(TARGET, text),
        available_per_arm=captured_int(AVAILABLE, text),
        per_day_per_arm=captured_int(DAILY, text) or captured_int(DAILY_ASSIGNED, text),
    )
    slots = [
        replace(terms, label=slot[1], quoted_total_cents=money(slot[2]), media_cents=None,
                required_per_arm=captured_int(TARGET, slot[3]),
                available_per_arm=captured_int(AVAILABLE, slot[3]),
                per_day_per_arm=captured_int(DAILY, slot[3]))
        for slot in SLOTS.finditer(note)
    ]
    return slots or [terms]
