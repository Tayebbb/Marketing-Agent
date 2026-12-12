from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
ROOT = CODE_DIR.parent
DATASET = ROOT / "dataset"
DEFAULT_INPUT = DATASET / "marketing_requests.csv"
DEFAULT_OUTPUT = ROOT / "output.csv"
TRACE_DIR = CODE_DIR / "traces"

NULL_SCOPE_CAP_POLICY = "uncapped"
CURRENT_MILESTONE = 2
