"""Persistent human-review queue for unresolved mandatory restrictions.

Nothing here simulates an approval: only `resolve` with a named reviewer can change a state, and a resolved
item still passes through `policy.decide` (BLOCKED stays final) and both verifiers.
"""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import config

DEFAULT_DB = Path(os.environ.get("REVIEW_DB", config.CODE_DIR / "review" / "review_queue.sqlite"))
ACTIONS = {"approve": "approved", "reject": "rejected", "request-evidence": "more_evidence"}
SCHEMA = """CREATE TABLE IF NOT EXISTS review_items (
 review_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, scope_id TEXT NOT NULL, ad_id TEXT NOT NULL,
 requirement TEXT NOT NULL, evidence_json TEXT NOT NULL, citations_json TEXT NOT NULL,
 model_interpretation TEXT NOT NULL DEFAULT '', uncertainty TEXT NOT NULL DEFAULT '',
 insufficiency_reason TEXT NOT NULL, financial_impact_cents INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','more_evidence')),
 resolution_note TEXT, reviewer TEXT, resolved_at TEXT, created_at TEXT NOT NULL)"""


def connect(path=None):
    path = Path(path or DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute(SCHEMA)
    return connection


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def enqueue(connection, *, review_id, case_id, scope_id, ad_id, requirement, evidence, impact_cents,
            reason, model_interpretation="", uncertainty=""):
    """Idempotent: an existing item (and its resolution) is never overwritten."""
    citations = sorted({item["source_id"] for item in evidence})
    connection.execute(
        "INSERT OR IGNORE INTO review_items (review_id, case_id, scope_id, ad_id, requirement, evidence_json,"
        " citations_json, model_interpretation, uncertainty, insufficiency_reason, financial_impact_cents,"
        " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (review_id, case_id, scope_id, ad_id, requirement, json.dumps(evidence, ensure_ascii=False),
         json.dumps(citations), model_interpretation, uncertainty, reason, int(impact_cents), now()))
    connection.commit()


def resolve(connection, review_id, action, reviewer, note=""):
    if action not in ACTIONS:
        raise ValueError(f"Unknown action {action!r}")
    if not (reviewer or "").strip():
        raise ValueError("A named reviewer is required")
    row = connection.execute("SELECT status FROM review_items WHERE review_id = ?", (review_id,)).fetchone()
    if row is None:
        raise KeyError(review_id)
    connection.execute(
        "UPDATE review_items SET status=?, reviewer=?, resolution_note=?, resolved_at=? WHERE review_id=?",
        (ACTIONS[action], reviewer.strip(), note, now(), review_id))
    connection.commit()


def load_resolutions(path=None):
    """review_id -> resolution for the policy. Absent store means no human decisions."""
    path = Path(path or DEFAULT_DB)
    if not path.is_file():
        return {}
    with closing(connect(path)) as connection:
        return {row["review_id"]: dict(row) for row in connection.execute(
            "SELECT * FROM review_items WHERE status IN ('approved','rejected')")}


def sync_from_traces(connection, trace_dir):
    """Queue every REVIEW_REQUIRED finding in saved case traces, with its largest fundable exposure."""
    count = 0
    for file in sorted(Path(trace_dir).glob("case_*.json")):
        trace = json.loads(file.read_text(encoding="utf-8"))
        caps = {(m["scope_id"], m["ad_id"]): m.get("cap_cents") or 0 for m in trace.get("metrics", [])
                if isinstance(m, dict)}
        for item in trace.get("m6_eligibility", []):
            if item.get("state") != "REVIEW_REQUIRED" or not item.get("review_id"):
                continue
            enqueue(connection, review_id=item["review_id"], case_id=trace["request"]["case_id"],
                    scope_id=item["scope_id"], ad_id=item["ad_id"], requirement=item["requirement"],
                    evidence=item["evidence"], impact_cents=caps.get((item["scope_id"], item["ad_id"]), 0),
                    reason="; ".join(item.get("reasons", [])) or "Mandatory restriction unresolved")
            count += 1
    return count


def cli(argv):
    parser = argparse.ArgumentParser(prog="main.py review")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list").add_argument("--status", default="pending")
    sub.add_parser("show").add_argument("review_id")
    sync = sub.add_parser("sync")
    sync.add_argument("traces", type=Path)
    for name in ACTIONS:
        item = sub.add_parser(name)
        item.add_argument("review_id")
        item.add_argument("--reviewer", required=True)
        item.add_argument("--note", default="")
    args = parser.parse_args(argv)
    with closing(connect(args.db)) as connection:
        if args.command == "list":
            for row in connection.execute("SELECT * FROM review_items WHERE status=? ORDER BY financial_impact_cents DESC",
                                          (args.status,)):
                print(f"{row['review_id']} {row['case_id']} {row['ad_id']} ${row['financial_impact_cents'] / 100:,.2f} "
                      f"{row['requirement']}")
        elif args.command == "show":
            row = connection.execute("SELECT * FROM review_items WHERE review_id=?", (args.review_id,)).fetchone()
            print(json.dumps(dict(row), indent=2, ensure_ascii=False) if row else "Not found")
        elif args.command == "sync":
            print(f"Queued {sync_from_traces(connection, args.traces)} findings")
        else:
            resolve(connection, args.review_id, args.command, args.reviewer, args.note)
            print(f"{args.review_id}: {ACTIONS[args.command]}")
    return 0


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
