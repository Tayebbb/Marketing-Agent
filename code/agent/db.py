import csv
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path

from .models import Request


def to_cents(value: str | int | float | None) -> int | None:
    if value is None or value == "":
        return None
    cents = Decimal(str(value)) * 100
    if not cents.is_finite() or cents != cents.to_integral_value():
        raise ValueError(f"Expected a monetary amount in whole cents, got {value!r}")
    return int(cents)


def read_requests(path: Path) -> list[Request]:
    with path.open(encoding="utf-8", newline="") as stream:
        return [
            Request(
                case_id=row["case_id"],
                campaign_id=row["campaign_id"],
                question=row["question"],
                as_of=date.fromisoformat(row["as_of"]),
                decision_deadline=date.fromisoformat(row["decision_deadline"])
                if row["decision_deadline"] else None,
                budget_cents=to_cents(row["budget_usd"]),
                objective=row["objective"],
                success_event=row["success_event"],
                outcome_value_cents=to_cents(row["outcome_value_usd"]),
                incentive_cents=to_cents(row["incentive_cost_usd"]),
                secondary_metric=row["secondary_metric"],
                secondary_operator=row["secondary_operator"],
                secondary_limit_pct=float(row["secondary_limit_pct"]),
            )
            for row in csv.DictReader(stream)
        ]


class Database:
    """Load small tables once from read-only SQLite connections."""

    def __init__(self, directory: Path):
        self.directory = directory

    def rows(self, table: str) -> list[sqlite3.Row]:
        if table not in {
            "case_scopes", "delivery_report", "ads",
            "outcome_reports", "secondary_reports", "ad_limits", "ab_tests", "video_segment_metrics",
        }:
            raise ValueError(f"Unknown evidence table {table!r}")
        uri = (self.directory / f"{table}.sqlite").resolve().as_uri()
        with closing(sqlite3.connect(f"{uri}?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(f"SELECT * FROM {table}").fetchall()
