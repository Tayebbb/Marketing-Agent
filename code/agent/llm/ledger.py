"""One execution-wide, concurrency-safe spend ledger shared by every billable model service."""

import json
from threading import Lock
from warnings import warn

from .decisions import append_usage


class BudgetExceeded(RuntimeError):
    pass


class Ledger:
    """Reserve before dispatch, then settle against actual usage. All state changes hold one lock."""

    def __init__(self, usage_path, *, stop_usd=150, warn_usd=100):
        self.usage_path = usage_path
        self.stop_usd = stop_usd
        self.warn_usd = warn_usd
        self.lock = Lock()
        self.reserved = 0.0
        self.spent = 0.0
        self.warned = False
        if usage_path.is_file():
            self.spent = sum(float(json.loads(line).get("cost_usd") or 0)
                             for line in usage_path.read_text(encoding="utf-8").splitlines() if line.strip())

    def reserve(self, amount):
        with self.lock:
            if self.spent + self.reserved + amount > self.stop_usd:
                raise BudgetExceeded("Run reached its spend ceiling")
            self.reserved += amount

    def settle(self, reservation, record):
        """Release the reservation and charge actual cost. Missing usage is charged at the reservation."""
        with self.lock:
            self.reserved -= reservation
            cost = record.get("cost_usd")
            if cost is None and record.get("status") != "cache_hit":
                cost = reservation if record.get("status") == "ok" else 0.0
                record["cost_usd_estimated"] = True
                record["cost_usd"] = cost
            self.spent += cost or 0
            append_usage(self.usage_path, record)
            if not self.warned and self.spent >= self.warn_usd:
                self.warned = True
                warn(f"Model spend reached ${self.spent:.2f}", RuntimeWarning)

    def release(self, reservation):
        with self.lock:
            self.reserved -= reservation
