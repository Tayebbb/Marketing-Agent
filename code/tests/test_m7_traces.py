import json
from pathlib import Path

import pytest

from agent import review

TRACES = Path(__file__).resolve().parents[1] / "traces" / "m7-recheck"


@pytest.mark.skipif(not TRACES.is_dir(), reason="m7-recheck traces not generated")
def test_no_funded_pair_lacks_cleared_gate():
    checked = 0
    for path in TRACES.glob("case_*.json"):
        trace = json.loads(path.read_text(encoding="utf-8"))
        permitted = {(g["scope_id"], g["ad_id"]) for g in trace["m6_eligibility"] if g["permits_spend"]}
        denied = {(g["scope_id"], g["ad_id"]) for g in trace["m6_eligibility"] if not g["permits_spend"]}
        for item in trace["allocations"]:
            pair = (item["scope_id"], item["ad_id"])
            assert pair not in denied, (path.name, pair)
            if item["cents"] > 0 and (item["scope_id"], item["ad_id"]) in permitted | denied:
                checked += 1
    assert checked > 0


@pytest.mark.skipif(not TRACES.is_dir(), reason="m7-recheck traces not generated")
def test_review_queue_syncs_from_traces(tmp_path):
    conn = review.connect(tmp_path / "q.sqlite")
    review.sync_from_traces(conn, TRACES)
    assert conn.execute("select count(*) from review_items").fetchone()[0] > 0
