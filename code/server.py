"""Read-only local API for browsing one saved run. Never plans, spends, or writes."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from agent import config
from agent.db import Database

DEFAULT_RUN = config.TRACE_DIR / "m7-replay-policyfix"
DIST = config.ROOT / "frontend" / "dist"
AXES = ("evidence", "reasoning", "decision", "overall")


def read_verdicts(path: Path) -> dict[str, dict]:
    """Read the per-case table. Verdicts live inside the run directory, so they always describe that run."""
    if not path.is_file():
        return {}
    verdicts = {}
    _, _, table = path.read_text(encoding="utf-8").partition("## Case verdicts")
    for line in table.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|", 6)]
        if len(cells) == 7 and re.fullmatch(r"case_\d+", cells[0]):
            verdicts[cells[0]] = {**dict(zip(AXES, cells[1:5])), "reason": cells[6]}
    return verdicts


def read_briefs(directory: Path) -> dict[str, dict]:
    briefs = {}
    for path in directory.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        campaign = re.search(r"campaign_\d+", text)
        if not campaign:
            continue
        client, _, title = text.splitlines()[0].lstrip("# ").partition(" · ")
        briefs[campaign.group()] = {"client": client, "title": title, "text": text}
    return briefs


class Run:
    def __init__(self, traces: Path, dataset: Path):
        self.traces = traces
        self.dataset = dataset
        self.verdicts = read_verdicts(traces / "evaluation" / "evaluation.md")
        self.briefs = read_briefs(dataset / "campaign_briefs")
        self.ads = {row["ad_id"]: dict(row) for row in Database(dataset).rows("ads")}
        self.cases = {}
        for path in traces.glob("case_*.json"):
            summary = self.summary(json.loads(path.read_text(encoding="utf-8")))
            self.cases[summary["id"]] = summary
        if not self.cases:
            raise FileNotFoundError(f"No case traces in {traces}")
        self.cases = dict(sorted(self.cases.items(), key=lambda item: int(item[0].split("_")[1])))

    def summary(self, trace: dict) -> dict:
        request = trace["request"]
        brief = self.briefs.get(request["campaign_id"], {})
        verdict = self.verdicts.get(request["case_id"])
        return {
            "id": request["case_id"],
            "client": brief.get("client", request["campaign_id"]),
            "campaign": brief.get("title", ""),
            "question": request["question"],
            "budget_cents": request["budget_cents"],
            "allocated_cents": sum(item["cents"] for item in trace["allocations"]),
            "needs_review": any(item["state"] == "REVIEW_REQUIRED" for item in trace.get("m6_eligibility", [])),
            "verdict": verdict["overall"] if verdict else None,
        }

    def media(self, ad_id: str) -> list[Path]:
        root = (self.dataset / "media").resolve()
        listed = (self.ads.get(ad_id, {}).get("media_path") or "").splitlines()
        paths = [(self.dataset / item.strip()).resolve() for item in listed if item.strip()]
        return [path for path in paths if path.is_relative_to(root) and path.is_file()]

    def detail(self, case_id: str) -> dict:
        trace = json.loads((self.traces / f"{case_id}.json").read_text(encoding="utf-8"))
        request, row = trace["request"], trace["final_row"]
        shipped = {(item["scope"]["scope_id"], item["ad_variant_id"]): item for item in json.loads(row[3])}
        funded = Counter()
        for item in trace["allocations"]:
            funded[item["scope_id"], item["ad_id"]] += item["cents"]
        gates = {(item["scope_id"], item["ad_id"]): item for item in trace.get("m6_eligibility", [])}
        scopes = {scope["scope_id"]: scope["dims"] for scope in trace["evidence"]["scopes"]}
        options = []
        for metric in trace["metrics"]:
            key = metric["scope_id"], metric["ad_id"]
            gate = gates.get(key, {})
            options.append({
                "scope_id": key[0], "ad_id": key[1],
                "placement": scopes.get(key[0], {}),
                "allocated_cents": funded[key],
                "cap_cents": metric["cap_cents"],
                "exclusion": metric["exclusion_reason"],
                "outcomes": metric["outcomes"],
                "spend_cents": metric["spend_cents"],
                "primary": shipped[key]["primary"],
                "secondary": shipped[key]["secondary"],
                "gate": {"state": gate.get("state"), "requirement": gate.get("requirement"),
                         "reasons": gate.get("reasons", []), "evidence": gate.get("evidence", [])},
            })
        options.sort(key=lambda item: -item["allocated_cents"])
        comparisons, creative = json.loads(row[5]), json.loads(row[4])
        used = {item["ad_id"] for item in options} | {item["ad_variant_id"] for item in creative}
        used |= {ad for item in comparisons for arm in item.get("results", []) for ad in arm["ad_variant_ids"]}
        return {
            **self.cases[case_id],
            "as_of": request["as_of"],
            "decision_deadline": request["decision_deadline"],
            "objective": request["objective"],
            "success_event": request["success_event"],
            "secondary": {"metric": request["secondary_metric"], "operator": request["secondary_operator"],
                          "limit_pct": request["secondary_limit_pct"]},
            "options": options,
            "ads": {ad_id: self.ad(ad_id) for ad_id in sorted(used) if ad_id in self.ads},
            "comparisons": comparisons,
            "creative": creative,
            "sources": json.loads(row[6]),
            "rationale": row[7],
            "brief": self.briefs.get(request["campaign_id"], {}).get("text", ""),
            "evaluation": self.verdicts.get(case_id),
            "verifiers_passed": trace["verifier"]["ok"] and trace["independent_verifier"]["ok"],
        }

    def ad(self, ad_id: str) -> dict:
        row = self.ads[ad_id]
        return {
            "copy": row["ad_copy"], "cta": row["cta"], "brand": row["brand"],
            "media": [{"url": f"/media/{ad_id}/{index}", "kind": "video" if path.suffix == ".mp4" else "image"}
                      for index, path in enumerate(self.media(ad_id))],
        }


def create_app(traces: Path = DEFAULT_RUN, dataset: Path = config.DATASET, dist: Path = DIST) -> FastAPI:
    run = Run(traces, dataset)
    app = FastAPI(title="Campaign review", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/api/cases")
    def cases():
        return {"run": run.traces.name, "cases": list(run.cases.values())}

    @app.get("/api/cases/{case_id}")
    def case(case_id: str):
        # Membership check first: the ID never reaches the filesystem unless it was loaded from it.
        if case_id not in run.cases:
            raise HTTPException(404, "Case not found")
        return run.detail(case_id)

    @app.get("/media/{ad_id}/{index}")
    def media(ad_id: str, index: int):
        files = run.media(ad_id)
        if not 0 <= index < len(files):
            raise HTTPException(404, "Media not found")
        return FileResponse(files[index], headers={"Cache-Control": "max-age=3600"})

    if (dist / "index.html").is_file():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/")
        @app.get("/case/{case_id}")
        def page(case_id: str = ""):
            return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Browse one saved run in the browser.")
    parser.add_argument("--traces", type=Path, default=DEFAULT_RUN, help="Run directory holding case_*.json")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    try:
        app = create_app(args.traces)
    except FileNotFoundError as error:
        parser.error(str(error))
    # Loopback only: there is no login.
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
