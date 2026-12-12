"""Responses calls with metered retries and a shared run budget."""

import random
from threading import Lock
from time import perf_counter, sleep
from warnings import warn

from ..config import MODEL_TOKEN_PRICES, RESPONSE_CACHE_WRITE_PRICES
from .decisions import append_usage, json_text, usage_record


class BudgetExceeded(RuntimeError):
    pass


class Responses:
    def __init__(self, client, usage_path, *, stop_usd=150, warn_usd=100):
        self.client = client
        self.usage_path = usage_path
        self.stop_usd = stop_usd
        self.warn_usd = warn_usd
        self.lock = Lock()
        self.reserved = 0.0
        self.warned = False
        self.spent = 0.0
        if usage_path.is_file():
            import json
            self.spent = sum(float(json.loads(line).get("cost_usd") or 0) for line in
                             usage_path.read_text(encoding="utf-8").splitlines())

    def create(self, case_id, purpose, model, **params):
        output_bound = params.setdefault("max_output_tokens", 4000)
        input_rate, _, output_rate = MODEL_TOKEN_PRICES[model]
        # Byte count overestimates ordinary input tokens and includes image data URLs.
        input_bound = len(json_text(params).encode("utf-8"))
        reservation = (input_bound * max(input_rate, RESPONSE_CACHE_WRITE_PRICES[model])
                       + output_bound * output_rate) / 1e6
        for attempt in range(3):
            with self.lock:
                if self.spent + self.reserved + reservation > self.stop_usd:
                    raise BudgetExceeded("Responses run reached its spend ceiling")
                self.reserved += reservation
            started = perf_counter()
            response, error = None, None
            try:
                response = self.client.responses.create(model=model, store=False, **params)
                return response
            except Exception as exc:
                error = exc
                status = getattr(exc, "status_code", 0) or 0
                if attempt == 2 or not (status in (408, 409, 429) or status >= 500 or
                                        type(exc).__name__ in ("APIConnectionError", "APITimeoutError")):
                    raise
            finally:
                record = usage_record(response, model, (perf_counter() - started) * 1000)
                record.update(case_id=case_id, purpose=purpose, attempt=attempt + 1,
                              status="error" if error else "ok",
                              error=type(error).__name__ if error else None)
                with self.lock:
                    self.reserved -= reservation
                    self.spent += record["cost_usd"] or 0
                    append_usage(self.usage_path, record)
                    if not self.warned and self.spent >= self.warn_usd:
                        self.warned = True
                        warn(f"Responses spend reached ${self.spent:.2f}", RuntimeWarning)
            sleep(0.4 * 2**attempt + random.random() * 0.3)
