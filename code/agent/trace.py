import hashlib
import json
from dataclasses import asdict, is_dataclass
from datetime import date
from fractions import Fraction
from pathlib import Path


def write_case_trace(directory: Path, case_id: str, trace: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{case_id}.json").open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(trace, stream, default=encode_trace_value, ensure_ascii=False, indent=2)
        stream.write("\n")


def write_trace_manifest(directory: Path, case_ids: list[str], output: Path) -> None:
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    manifest = {"cases": case_ids, "csv_sha256": digest}
    (directory / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n",
    )


def encode_trace_value(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Fraction):
        return {"numerator": value.numerator, "denominator": value.denominator}
    raise TypeError(f"Unsupported trace value {type(value).__name__}")
