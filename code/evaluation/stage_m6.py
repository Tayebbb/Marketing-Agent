"""Prepare submission archives from verified files without uploading them."""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.db import read_requests
from evaluation.conformance import check_code_layout, check_local

ROOT = Path(__file__).resolve().parents[2]
CODE = ROOT / "code"
TRACES = CODE / "traces"
SCORED = TRACES / "m6-final"
DATASET = ROOT / "dataset"

TOKEN = re.compile(
    r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{28,}|gh[pousr]_[A-Za-z0-9]{30,}|"
    r"github_pat_[A-Za-z0-9_]{35,}|(?:eyJ[A-Za-z0-9_-]{12,})\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}",
)
PRIVATE = re.compile(r"-----BEGIN (?:OPENSSH|RSA|EC|DSA|ENCRYPTED) PRIVATE KEY-----.*?-----END [^-]+-----", re.S)
INLINE_MEDIA = re.compile(r"data:(?:image|audio|video)/[\w.+-]+;base64,[A-Za-z0-9+/=]+")
AUTH_HEADER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{16,}")
EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]{2,}@[\w.-]+\.[A-Za-z]{2,}(?![\w.+-])")
SENSITIVE_KEYS = {"authorization", "cookie", "set-cookie", "access_token", "refresh_token", "id_token", "api_key",
                  "openai_api_key", "password", "private_key", "client_secret"}


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def stage_code(target):
    for name in ("README.md", "main.py", "requirements.txt"):
        copy(CODE / name, target / name)
    for directory in ("agent", "evaluation", "tests"):
        for file in (CODE / directory).rglob("*"):
            if file.is_file() and "__pycache__" not in file.parts and file.suffix in (".py", ".md", ".json", ".jsonl"):
                copy(file, target / file.relative_to(CODE))
    for file in SCORED.iterdir():
        if file.is_file() and file.suffix in (".json", ".jsonl"):
            copy(file, target / file.relative_to(CODE))
    copy(TRACES / "m3-baseline" / "output.csv", target / "traces" / "m3-baseline" / "reference.csv")
    for name in ("evaluation.md", "summary.json", "usage_report.md"):
        copy(TRACES / "m5-baseline" / name, target / "traces" / "m5-baseline" / name)
    if (TRACES / "m6-baseline").is_dir():
        for name in ("reference.csv", "summary.json"):
            copy(TRACES / "m6-baseline" / name, target / "traces" / "m6-baseline" / name)
    sample_ids = {item.case_id for item in read_requests(DATASET / "sample_marketing_requests.csv")}
    # Keep the source fields and actual worked-sample rows without the forty
    # extra hard-benchmark cases in the same historical CSV.
    benchmark_path = target / "traces" / "m4-model-benchmark" / "sol.csv"
    benchmark_path.parent.mkdir(parents=True, exist_ok=True)
    with (TRACES / "m4-model-benchmark" / "sol.csv").open(encoding="utf-8", newline="") as original:
        reader = csv.DictReader(original)
        with benchmark_path.open("w", encoding="utf-8", newline="") as exported:
            writer = csv.DictWriter(exported, fieldnames=reader.fieldnames, lineterminator="\n")
            writer.writeheader()
            writer.writerows(row for row in reader if row["case_id"] in sample_ids)
    for case_id in sorted(sample_ids):
        for source in ("m4-benchmark-sol", "m3-samples"):
            file = TRACES / source / f"{case_id}.json"
            if file.is_file():
                copy(file, target / file.relative_to(CODE))
    development = {"m4-api-smoke", "m4-agent-smoke", "m4-benchmark-sol", "m4-benchmark-astra", "m4-media-benchmark"}
    for file in TRACES.glob("*/usage.jsonl"):
        if file.parent.name in development or file.parent.name.startswith("decision-benchmark-"):
            copy(file, target / file.relative_to(CODE))


def redact(value, counts, known, home, key=""):
    if isinstance(value, dict):
        if value.get("type") in ("image", "audio", "video") and isinstance(value.get("data"), str):
            value = {**value, "data": "[REDACTED inline media]"}
            counts["media"] += 1
        return {name: redact(item, counts, known, home, name) for name, item in value.items()}
    if isinstance(value, list):
        return [redact(item, counts, known, home) for item in value]
    if not isinstance(value, str):
        return value
    if key.casefold() in SENSITIVE_KEYS and value:
        counts["credential"] += 1
        return "[REDACTED credential]"
    for secret in known:
        if secret in value:
            counts["credential"] += value.count(secret)
            value = value.replace(secret, "[REDACTED credential]")
    for pattern, category in ((TOKEN, "credential"), (PRIVATE, "credential"), (AUTH_HEADER, "credential"),
                              (INLINE_MEDIA, "media"), (EMAIL, "email")):
        value, n = pattern.subn(f"[REDACTED {category}]", value)
        counts[category] += n
    value, n = home.subn("[USER_PROFILE]", value)
    counts["profile_path"] += n
    return value


def stage_development(target):
    profile = Path.home()
    home = re.compile(re.escape(profile.as_posix()).replace("/", r"[/\\]"), re.I)
    known = tuple({os.environ.get(name, "") for name in ("OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY")} - {""})
    sources = []
    for file in (profile / ".codex" / "sessions").rglob("rollout-*.jsonl"):
        with file.open(encoding="utf-8") as stream:
            try:
                metadata = json.loads(stream.readline())
            except (ValueError, OSError):
                continue
        if "hackerrank-orchestrate-december26" in str(metadata.get("payload", {}).get("cwd", "")).casefold():
            sources.append((file, f"codex/{file.name}"))
    for file in (profile / ".copilot" / "session-state").glob("*/workspace.yaml"):
        if "hackerrank-orchestrate-december26" in file.read_text(encoding="utf-8").casefold():
            events = file.with_name("events.jsonl")
            if events.is_file():
                sources.append((events, f"copilot/{file.parent.name}/events.jsonl"))
    results = []
    for source, name in sorted(sources):
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        counts = Counter()
        with source.open(encoding="utf-8") as live, destination.open("w", encoding="utf-8", newline="\n") as staged:
            for line in live:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    counts["incomplete_lines"] += 1
                    continue
                clean = redact(record, counts, known, home)
                encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
                if any(secret in encoded for secret in known) or TOKEN.search(encoded) or INLINE_MEDIA.search(encoded):
                    raise ValueError(f"Sensitive value remained in staged transcript {name}")
                staged.write(encoded + "\n")
                counts["records"] += 1
        results.append({"file": name, **counts})
    if not results:
        raise ValueError("No challenge-specific raw development sessions were found")
    return results


def archive_directory(directory, target, prefix=""):
    with ZipFile(target, "w", ZIP_DEFLATED, compresslevel=6) as archive:
        for file in sorted(directory.rglob("*")):
            if file.is_file():
                archive.write(file, prefix + file.relative_to(directory).as_posix())


def check_log():
    log = (ROOT / "log.txt").read_text(encoding="utf-8")
    known = (os.environ.get(name) for name in ("OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY"))
    if any(secret and secret in log for secret in known) or any(pattern.search(log) for pattern in (TOKEN, PRIVATE, AUTH_HEADER)):
        raise ValueError("The shared log contains a possible credential. Review it before staging the transcript.")


def publish(artifact, staging):
    destination = ROOT / artifact.name
    if destination.exists():
        destination.replace(staging / f"previous-{destination.name}")
    artifact.replace(destination)
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("code", "transcript", "all"), default="all")
    args = parser.parse_args(argv)
    staging = ROOT / "submission-stage" / datetime.now().strftime("m6-%Y%m%dT%H%M%S%f")
    staging.mkdir(parents=True)
    if args.kind in ("code", "all"):
        expected = {request.case_id for request in read_requests(DATASET / "marketing_requests.csv")}
        errors = check_local(ROOT / "output.csv", CODE / "evaluation" / "evaluation.md",
                             CODE / "evaluation" / "usage_report.md", SCORED, expected)
        if errors:
            raise SystemExit("\n".join(errors))
        directory = staging / "code"
        stage_code(directory)
        zipped = staging / "code.zip"
        archive_directory(directory, zipped)
        extracted = staging / "code-check"
        with ZipFile(zipped) as archive:
            errors = check_code_layout(archive.namelist(), archive.read, expected)
            if errors or archive.testzip():
                raise SystemExit("\n".join(errors) or "ZIP integrity failed")
            archive.extractall(extracted)
        rebuilt = staging / "reconstructed.csv"
        subprocess.run([sys.executable, "-B", "main.py", "--from-traces", "traces/m6-final", "--output", str(rebuilt)],
                       cwd=extracted, check=True)
        if rebuilt.read_bytes() != (ROOT / "output.csv").read_bytes():
            raise SystemExit("Extracted code archive did not rebuild the submitted CSV")
        print(f"Verified code archive {publish(zipped, staging)}")
    if args.kind in ("transcript", "all"):
        check_log()
        results = stage_development(staging / "agent-trace")
        (staging / "trace-audit.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        inner = staging / "agent-trace.zip"
        archive_directory(staging / "agent-trace", inner, "agent-trace/")
        with ZipFile(inner) as archive:
            if archive.testzip():
                raise SystemExit("Raw trace ZIP integrity failed")
        outer = staging / "chat_transcript.zip"
        with ZipFile(outer, "w", ZIP_DEFLATED) as archive:
            archive.write(ROOT / "log.txt", "log.txt")
            archive.write(inner, "agent-trace.zip")
        with ZipFile(outer) as archive:
            if sorted(archive.namelist()) != ["agent-trace.zip", "log.txt"] or archive.testzip():
                raise SystemExit("Chat transcript ZIP layout or integrity failed")
        print(f"Verified transcript snapshot {publish(outer, staging)}")
        publish(inner, staging)
        print(json.dumps(results))
    print(f"Staging and verification artifacts {staging}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
