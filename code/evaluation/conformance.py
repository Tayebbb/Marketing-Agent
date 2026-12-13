"""Validate existing submission files or staging without creating archives."""

import argparse
import io
import json
import re
import sys
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.db import read_requests
from evaluation.audit import parse_row, read_csv

ROOT = Path(__file__).resolve().parents[2]
VERDICT = re.compile(r"^\| (case_\d+) \| (PASS|WARN|FAIL) \| (PASS|WARN|FAIL) \| "
                     r"(PASS|WARN|FAIL) \| (PASS|WARN|FAIL) \| [^|]+ \| .+ \|$", re.M)
EXCLUDED = {".venv", "venv", ".git", "dataset", "node_modules", "__pycache__", ".pytest_cache",
            ".mypy_cache", ".ruff_cache", ".vscode", ".idea", "build", "dist", "output.csv", "log.txt", "auth.json"}
SECRET = re.compile(rb"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{28,}|gh[pousr]_[A-Za-z0-9]{30,}|"
                    rb"github_pat_[A-Za-z0-9_]{35,}|-----BEGIN (?:OPENSSH|RSA|EC|DSA|ENCRYPTED) PRIVATE KEY-----")


def report_errors(evaluation, usage, expected):
    recorded = VERDICT.findall(evaluation)
    errors = coverage_errors(Counter(row[0] for row in recorded), expected, "evaluation verdicts")
    levels = {"PASS": 0, "WARN": 1, "FAIL": 2}
    for case_id, evidence, reasoning, decision, overall in recorded:
        if max((evidence, reasoning, decision), key=levels.get) != overall:
            errors.append(f"Inconsistent overall verdict for {case_id}")
    for label in ("Scored M4 run", "Provider", "Input", "Output", "Cached input", "per scored request"):
        if label not in usage:
            errors.append(f"Usage report missing {label}")
    return errors


def coverage_errors(actual, expected, label):
    missing = sorted(expected - actual.keys())
    extra = sorted(actual.keys() - expected)
    duplicates = sorted(key for key, count in actual.items() if count != 1)
    messages = []
    for category, values in (("missing", missing), ("unexpected", extra), ("duplicate", duplicates)):
        if values:
            messages.append(f"{label} {category} {len(values)} case IDs ({', '.join(values[:5])})")
    return messages


def trace_errors(names, expected):
    names = list(names)
    if any("m6-final" in PurePosixPath(name).parts for name in names):
        names = [name for name in names if "m6-final" in PurePosixPath(name).parts]
    traces = Counter(PurePosixPath(name).stem for name in names
                     if re.fullmatch(r"case_\d+\.json", PurePosixPath(name).name)
                     and "first-pass-comparison-fallbacks" not in PurePosixPath(name).parts
                     and "checkpoints" not in PurePosixPath(name).parts)
    return coverage_errors(traces, expected, "scored traces")


def check_local(csv_path, evaluation, usage, trace_dir, expected):
    errors = []
    try:
        data = csv_path.read_bytes()
        data.decode("utf-8")
        if b"\r" in data or not data.endswith(b"\n") or data.startswith(b"\xef\xbb\xbf"):
            errors.append("output.csv requires UTF-8 without BOM and LF line endings")
        rows = read_csv(csv_path)
        errors.extend(coverage_errors(Counter(rows.keys()), expected, "output.csv"))
        for identifier, row in rows.items():
            parsed = parse_row(row)
            for key, raw in row.items():
                if key.endswith("_json") and raw != json.dumps(parsed[key], separators=(",", ":"),
                                                               ensure_ascii=False, allow_nan=False):
                    errors.append(f"{identifier} {key} is not compact single-line JSON")
    except (OSError, UnicodeError, ValueError) as exc:
        errors.append(f"Invalid output.csv ({exc})")
    for path in (evaluation, usage):
        if not path.is_file():
            errors.append(f"Missing {path.name}")
    if evaluation.is_file() and usage.is_file():
        errors.extend(report_errors(evaluation.read_text(encoding="utf-8"), usage.read_text(encoding="utf-8"), expected))
        for path in (evaluation, usage):
            if SECRET.search(path.read_bytes()):
                errors.append(f"Possible credential in {path.name}")
    errors.extend(trace_errors((path.name for path in trace_dir.glob("case_*.json")), expected))
    for path in trace_dir.glob("case_*.json"):
        try:
            raw = path.read_bytes()
            if json.loads(raw).get("request", {}).get("case_id") != path.stem:
                errors.append(f"Trace case ID does not match {path.name}")
            if SECRET.search(raw):
                errors.append(f"Possible credential in {path.name}")
        except (UnicodeError, ValueError, AttributeError):
            errors.append(f"Invalid trace {path.name}")
    return errors


def check_code_layout(names, read_bytes, expected):
    errors = []
    duplicate_paths = [name for name, count in Counter(names).items() if count > 1]
    if duplicate_paths:
        errors.append(f"Duplicate archive paths ({', '.join(duplicate_paths[:5])})")
    for name in names:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
            errors.append(f"Unsafe archive path {name}")
            continue
        if EXCLUDED.intersection(path.parts) or any(part.startswith(".env") for part in path.parts) or (
                path.suffix.lower() in (".zip", ".7z", ".tar", ".gz", ".pyc", ".sqlite")):
            errors.append(f"Excluded path in code artifacts {name}")
            continue
        if path.suffix.lower() in (".py", ".md", ".json", ".jsonl", ".txt", ".toml", ".yaml", ".yml", ".ini", ".csv"):
            data = read_bytes(name)
            if SECRET.search(data):
                errors.append(f"Possible credential in {name}")
            if re.fullmatch(r"case_\d+\.json", path.name):
                try:
                    if json.loads(data).get("request", {}).get("case_id") != path.stem:
                        errors.append(f"Trace case ID does not match {name}")
                except (UnicodeError, ValueError, AttributeError):
                    errors.append(f"Invalid trace {name}")
    requirements = {"main.py", "agent/__init__.py", "README.md", "requirements.txt",
                    "evaluation/evaluation.md", "evaluation/usage_report.md"}
    if missing := requirements - set(names):
        errors.append("Missing root files in code artifacts " + ", ".join(sorted(missing)))
    if "README.md" in names:
        readme = read_bytes("README.md").decode("utf-8", errors="replace")
        if not re.search(r"\b(?:python(?:3)?|py|uv\s+run)\s+(?:\./)?(?:code/)?main\.py\b", readme):
            errors.append("Staged README has no reproducible main.py command")
    if {"evaluation/evaluation.md", "evaluation/usage_report.md"} <= set(names):
        errors.extend(report_errors(read_bytes("evaluation/evaluation.md").decode("utf-8"),
                                    read_bytes("evaluation/usage_report.md").decode("utf-8"), expected))
    errors.extend(trace_errors(names, expected))
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "dataset" / "marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=ROOT / "output.csv")
    traces = ROOT / "code" / "traces"
    parser.add_argument("--traces", type=Path, default=traces / ("m6-final" if (traces / "m6-final" / "manifest.json").is_file()
                                                                 else "m4-scored"))
    parser.add_argument("--evaluation", type=Path, default=Path(__file__).with_name("evaluation.md"))
    parser.add_argument("--usage", type=Path, default=Path(__file__).with_name("usage_report.md"))
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--code-zip", type=Path)
    parser.add_argument("--transcript-zip", type=Path)
    opts = parser.parse_args(argv)
    expected = {request.case_id for request in read_requests(opts.input)}
    errors = check_local(opts.output, opts.evaluation, opts.usage, opts.traces, expected)
    try:
        if opts.stage:
            names = [path.relative_to(opts.stage).as_posix() for path in opts.stage.rglob("*") if path.is_file()]
            errors.extend(check_code_layout(names, lambda name: (opts.stage / name).read_bytes(), expected))
        if opts.code_zip:
            with zipfile.ZipFile(opts.code_zip) as archive:
                members = [item.filename for item in archive.infolist() if not item.is_dir()]
                errors.extend(check_code_layout(members, archive.read, expected))
        if opts.transcript_zip:
            with zipfile.ZipFile(opts.transcript_zip) as archive:
                if sorted(archive.namelist()) != ["agent-trace.zip", "log.txt"]:
                    errors.append("Transcript ZIP must have exactly agent-trace.zip and log.txt at its root")
                else:
                    if SECRET.search(archive.read("log.txt")):
                        errors.append("Possible credential in development transcript")
                    with zipfile.ZipFile(io.BytesIO(archive.read("agent-trace.zip"))) as inner:
                        if not inner.infolist():
                            errors.append("Agent trace ZIP is empty")
                        for name in inner.namelist():
                            path = PurePosixPath(name)
                            if (path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name
                                    or len(path.parts) < 3 or path.parts[0] != "agent-trace" or path.suffix != ".jsonl"):
                                errors.append(f"Unexpected development trace path {name}")
                                continue
                            if SECRET.search(inner.read(name)):
                                errors.append(f"Possible credential in development trace {name}")
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        errors.append(f"Unable to inspect requested packaging ({exc})")
    for error in errors:
        print("FAIL " + error)
    if not errors:
        print(f"PASS {len(expected)} case IDs, CSV, reports and scored trace coverage")
        if not (opts.stage or opts.code_zip or opts.transcript_zip):
            print("M6 packaging checks pending until a staging directory or archive is supplied.")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
