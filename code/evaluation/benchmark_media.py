"""Precompute basic media observations and compare optional frame predicates."""

import argparse
import base64
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import config
from agent.db import Database
from agent.evidence import EvidenceStore
from agent.llm.client import Responses
from agent.llm.decisions import Decisions
from agent.llm.vision import Vision, extract_frame, frame_times


def main():
    import openai

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    directory = config.TRACE_DIR / "m4-media-benchmark"
    report_path = directory / "report.json"
    prior = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    completed = {row["media_path"]: row for row in prior.get("observations", [])
                 if row["result"].get("observations") is not None}
    paths = sorted(path for path in (config.DATASET / "media").rglob("*")
                   if path.suffix.lower() in (".jpg", ".mp4"))
    store = EvidenceStore(Database(config.DATASET))
    grouped = defaultdict(list)
    for delivery, rows in store.segments.items():
        ad = store.delivery_by_id[delivery]["ad_id"]
        grouped[store.ads[ad]["media_path"]].extend(rows)
    with openai.OpenAI(max_retries=0, timeout=45) as client:
        responses = Responses(client, directory / "usage.jsonl", stop_usd=5, warn_usd=4)
        vision = Vision(responses, config.DATASET, config.TRACE_DIR / "vision-cache")
        decisions = Decisions(client, directory / "usage.jsonl", config.TRACE_DIR / "decision-cache",
                              usage_lock=responses.lock)

        def precompute(path):
            relative = path.relative_to(config.DATASET).as_posix()
            if relative in completed:
                return completed[relative]
            times = frame_times(grouped[relative]) if path.suffix == ".mp4" else [0]
            try:
                result = vision.observe(f"media:{path.stem}", path, times, "")
            except Exception as exc:
                result = {"error": type(exc).__name__}
            return {"media_path": relative, "selected_times_ms": times, "result": result}

        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            observations = list(pool.map(precompute, paths))
        result_rows = prior.get("comparison", [])
        observed = [row for row in observations if row["result"].get("observations")]
        jpg = [row for row in observed if row["media_path"].endswith(".jpg")]
        mp4 = [row for row in observed if row["media_path"].endswith(".mp4")]
        for row in ([] if result_rows else [*jpg[:4], *mp4[:4]]):
            item = next((item for item in row["result"]["observations"]
                         if item["visible_objects"] and item["frame_ms"] is not None), None)
            if item is None:
                continue
            path = config.DATASET / row["media_path"]
            frame = extract_frame(path, item["frame_ms"])
            if not frame:
                continue
            frame_url = "data:image/jpeg;base64," + base64.b64encode(frame).decode()
            for value, reference in ((item["visible_objects"][0], True), ("a lime-green scuba tank with pink balloons", False)):
                predicate = f"Does this exact frame visibly show {value}? Judge from the image alone."
                answer = decisions.check_frame(f"media:{path.stem}", frame_url, predicate, {})
                result_rows.append({"media_path": row["media_path"], "frame_ms": item["frame_ms"],
                                    "predicate": predicate, "responses_observation_reference": reference,
                                    **answer})
    readable = sum(row["result"].get("observations") is not None for row in observations)
    judged = [row for row in result_rows if row["answer"].get("type") == "predicate"]
    agrees = sum((row["answer"]["probability"] >= 0.5) == row["responses_observation_reference"] for row in judged)
    result = {"media": len(paths), "observed": readable, "visual_predicates": len(result_rows),
              "predicates_answered": len(judged), "agrees_with_response_observation": agrees,
              "observations": observations, "comparison": result_rows}
    directory.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key not in ("observations", "comparison")}))
    return int(readable != len(paths))


if __name__ == "__main__":
    raise SystemExit(main())
