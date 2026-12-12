from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
ROOT = CODE_DIR.parent
DATASET = ROOT / "dataset"
DEFAULT_INPUT = DATASET / "marketing_requests.csv"
DEFAULT_OUTPUT = ROOT / "output.csv"
TRACE_DIR = CODE_DIR / "traces"

NULL_SCOPE_CAP_POLICY = "uncapped"
CURRENT_MILESTONE = 3

DECISIONS_MODEL = "gpt-6-luna"
RESPONSES_MODEL = "gpt-6.2-sol"
ESCALATION_MODEL = "gpt-6.3-astra"
# Standard short-context USD per million tokens: input, cached input, output.
MODEL_TOKEN_PRICES = {
    DECISIONS_MODEL: (0.10, 0.01, 0.50),
    RESPONSES_MODEL: (2.00, 0.10, 10.00),
    ESCALATION_MODEL: (8.00, 0.40, 40.00),
    "gpt-6.1-terra": (1.00, 0.05, 5.00),
}
DECISIONS_CACHE_WRITE_PRICE = 0.125
RESPONSE_CACHE_WRITE_PRICES = {
    DECISIONS_MODEL: 0.125,
    RESPONSES_MODEL: 2.50,
    ESCALATION_MODEL: 10.00,
    "gpt-6.1-terra": 1.25,
}
