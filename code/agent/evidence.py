from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from sqlite3 import Row

from .db import Database, to_cents
from .models import CandidateEvidence, ReportPick, Request, Scope

SCOPE_DIMS = ("country", "region", "audience", "platform", "channel", "device", "os",
              "language", "age_band")


def group_rows(rows: list[Row], *keys: str) -> dict:
    grouped = defaultdict(list)
    for row in rows:
        key = row[keys[0]] if len(keys) == 1 else tuple(row[key] for key in keys)
        grouped[key].append(row)
    return grouped


class EvidenceStore:
    def __init__(self, db: Database):
        self.directory = db.directory
        self.scopes = group_rows(db.rows("case_scopes"), "case_id")
        deliveries = db.rows("delivery_report")
        self.deliveries = group_rows(deliveries, "scope_id")
        self.delivery_by_id = {row["delivery_id"]: row for row in deliveries}
        self.ads = {row["ad_id"]: row for row in db.rows("ads")}
        outcome_rows = db.rows("outcome_reports")
        self.outcomes = group_rows(
            [row for row in outcome_rows if row["stage"] == "outcome"], "delivery_id", "event",
        )
        self.funnel = group_rows(
            [row for row in outcome_rows if row["stage"] == "funnel"], "delivery_id",
        )
        self.secondary = group_rows(db.rows("secondary_reports"), "delivery_id", "metric")
        self.limits = group_rows(db.rows("ad_limits"), "scope_id", "ad_id")
        self.comparisons = group_rows(db.rows("ab_tests"), "comparison_id")
        self.segments = group_rows(db.rows("video_segment_metrics"), "delivery_id")


@dataclass
class Snapshot:
    scopes: dict[str, Scope]
    candidates: list[CandidateEvidence]
    deliveries: dict[str, Row]
    excluded_deliveries: list[dict]
    outcomes: dict[str, ReportPick]
    secondary: dict[str, ReportPick]
    funnel: dict[str, Row]
    ties: list[dict]


def latest_visible(
    rows: list[Row], cutoff: date, report_kind: str, ties: list[dict],
) -> ReportPick | None:
    visible = [row for row in rows if date.fromisoformat(row["reported_on"]) <= cutoff]
    if not visible:
        return None

    latest_date = max(row["reported_on"] for row in visible)
    groups = group_rows(visible, "reported_on")
    for reported_on, tied in sorted(groups.items()):
        if len(tied) < 2:
            continue
        ordered = sorted(tied, key=report_order)
        ties.append({
            "kind": report_kind, "delivery_id": ordered[0]["delivery_id"],
            "reported_on": reported_on, "report_ids": [row["report_id"] for row in ordered],
            "selected_report_id": ordered[-1]["report_id"] if reported_on == latest_date else None,
        })
    row = max(visible, key=report_order)
    if report_kind == "outcome":
        value = row["count"]
        status = "confirmed" if value is not None else "pending"
    else:
        numerator, denominator = row["numerator"], row["denominator"]
        value = None
        if denominator is None or denominator == 0:
            status = "unavailable"
        elif numerator is None:
            status = "pending"
        else:
            value = (numerator, denominator)
            status = "confirmed"
    return ReportPick(
        row["report_id"], value, date.fromisoformat(row["reported_on"]),
        date.fromisoformat(row["settles_on"]) if row["settles_on"] else None, status,
    )


def report_order(row: Row) -> tuple[str, int, str]:
    report_id = row["report_id"]
    return row["reported_on"], int(report_id.rsplit("_", 1)[1]), report_id


def aggregate_pair(
    scope_id: str, ad_id: str, deliveries: list[Row],
    outcomes: dict[str, ReportPick], secondary: dict[str, ReportPick],
) -> CandidateEvidence:
    delivery_ids = [row["delivery_id"] for row in deliveries]
    outcome_picks = [outcomes[key] for key in delivery_ids if key in outcomes]
    secondary_picks = [secondary[key] for key in delivery_ids if key in secondary]
    outcome_status = aggregate_status(outcome_picks, len(delivery_ids))
    sec_status = aggregate_status(secondary_picks, len(delivery_ids))
    sec_num, sec_den = None, None
    if sec_status == "confirmed":
        sec_num = sum(pick.value[0] for pick in secondary_picks)
        sec_den = sum(pick.value[1] for pick in secondary_picks)
    return CandidateEvidence(
        scope_id, ad_id, delivery_ids, sum(to_cents(row["spend_usd"]) for row in deliveries),
        sum(pick.value for pick in outcome_picks) if outcome_status == "confirmed" else None,
        outcome_status, [pick.report_id for pick in outcome_picks],
        sec_num, sec_den, sec_status, [pick.report_id for pick in secondary_picks],
    )


def aggregate_status(picks: list[ReportPick], expected_count: int) -> str:
    if any(pick.status == "pending" for pick in picks):
        return "pending"
    if not picks or len(picks) < expected_count or any(pick.status == "unavailable" for pick in picks):
        return "unavailable"
    return "confirmed"


def build_candidates(request: Request, store: EvidenceStore) -> Snapshot:
    scopes = {
        row["scope_id"]: Scope(
            row["scope_id"], row["case_id"], bool(row["eligible"]),
            to_cents(row["max_spend_usd"]), {key: row[key] for key in SCOPE_DIMS},
        )
        for row in store.scopes.get(request.case_id, [])
    }
    snapshot = Snapshot(scopes, [], {}, [], {}, {}, {}, [])
    by_pair = defaultdict(list)
    cutoff = request.as_of.isoformat()
    for scope in scopes.values():
        for row in store.deliveries.get(scope.scope_id, []):
            delivery_id, ad_id = row["delivery_id"], row["ad_id"]
            ad = store.ads.get(ad_id)
            if row["delivery_date"] > cutoff:
                exclusion = "after_cutoff"
            elif not scope.eligible:
                exclusion = "ineligible_scope"
            elif ad is None or ad["ad_source"] != "campaign":
                exclusion = "not_campaign_ad"
            elif ad["campaign_id"] != request.campaign_id:
                exclusion = "different_campaign"
            else:
                exclusion = None
            if exclusion:
                snapshot.excluded_deliveries.append(
                    {"delivery_id": delivery_id, "scope_id": scope.scope_id,
                     "ad_id": ad_id, "reason": exclusion},
                )
                continue

            snapshot.deliveries[delivery_id] = row
            by_pair[scope.scope_id, ad_id].append(row)
            for kind, series, picks in (
                ("outcome", store.outcomes.get((delivery_id, request.success_event), []),
                 snapshot.outcomes),
                ("secondary", store.secondary.get((delivery_id, request.secondary_metric), []),
                 snapshot.secondary),
            ):
                report = latest_visible(series, request.as_of, kind, snapshot.ties)
                if report is not None:
                    picks[delivery_id] = report
            if delivery_id not in snapshot.outcomes:
                for funnel in store.funnel.get(delivery_id, []):
                    if funnel["reported_on"] <= cutoff:
                        snapshot.funnel[funnel["report_id"]] = funnel

    for (scope_id, ad_id), rows in sorted(by_pair.items()):
        snapshot.candidates.append(aggregate_pair(
            scope_id, ad_id, sorted(rows, key=lambda row: row["delivery_id"]),
            snapshot.outcomes, snapshot.secondary,
        ))
    return snapshot
