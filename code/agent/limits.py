import re
from datetime import date
from sqlite3 import Row

from .db import to_cents
from .models import EffectiveLimit, Scope

NOT_CURRENT = re.compile(r"not approved for the current booking|next[- ]cycle", re.IGNORECASE)


def select_effective_limit(rows: list[Row], as_of: date) -> tuple[EffectiveLimit, list[dict]]:
    cutoff = as_of.isoformat()
    eligible = []
    decisions = []
    for row in sorted(rows, key=lambda row: row["limit_id"]):
        if row["effective_on"] > cutoff or row["reported_on"] > cutoff:
            decision = "after_cutoff"
        elif NOT_CURRENT.search(row["reason"]):
            decision = "not_current"
        else:
            decision = "superseded"
            eligible.append(row)
        decisions.append({**dict(row), "decision": decision})

    if not eligible:
        return EffectiveLimit(None, None, None, "", "none"), decisions
    row = max(eligible, key=lambda row: (row["effective_on"], row["reported_on"], row["limit_id"]))
    for decision in decisions:
        if decision["limit_id"] == row["limit_id"]:
            decision["decision"] = "selected"
    return EffectiveLimit(
        row["limit_id"], to_cents(row["max_spend_usd"]), row["remaining_capacity"],
        row["reason"], "operational_capacity" if row["remaining_capacity"] is not None else "cap_only",
    ), decisions


def scope_room(scope: Scope, budget_cents: int, policy: str) -> int:
    if policy not in {"uncapped", "exclude"}:
        raise ValueError(f"Invalid null scope cap policy {policy!r}")
    if not scope.eligible:
        return 0
    if scope.max_spend_cents is not None:
        return scope.max_spend_cents
    return budget_cents if policy == "uncapped" else 0


def pair_cap(scope: Scope, limit: EffectiveLimit, budget_cents: int, policy: str) -> int:
    if limit.remaining_capacity == 0 or not scope.eligible:
        return 0
    if scope.max_spend_cents is None and policy == "exclude":
        return 0
    caps = [cap for cap in (scope.max_spend_cents, limit.max_spend_cents) if cap is not None]
    return min(caps, default=budget_cents)
