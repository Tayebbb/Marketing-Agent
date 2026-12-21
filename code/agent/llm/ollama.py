"""Minimal local Ollama chat client for schema-constrained, non-authoritative proposals."""

import json
import os
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


class Ollama:
    def __init__(self, model, base_url=None, timeout=90):
        self.model = model
        self.base_url = (base_url or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/") + "/"
        self.timeout = timeout
        self.last_usage = {}

    def _request(self, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = Request(urljoin(self.base_url, path), data=data,
                          headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError) as exc:
            raise RuntimeError(f"Ollama request failed ({path}): {exc}") from exc

    def installed_models(self):
        result = self._request("api/tags")
        return {item["name"] for item in result.get("models", []) if isinstance(item, dict) and item.get("name")}

    def require_model(self):
        available = self.installed_models()
        if self.model not in available and f"{self.model}:latest" not in available:
            raise RuntimeError(f"Local model {self.model!r} is not installed; available: {sorted(available)}")

    def __call__(self, messages, *, schema):
        started = perf_counter()
        result = self._request("api/chat", {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "format": schema,
            "options": {"temperature": 0, "num_predict": 1200},
        })
        self.last_usage = {
            "model": self.model,
            "service": "ollama_local",
            "prompt_tokens": result.get("prompt_eval_count"),
            "output_tokens": result.get("eval_count"),
            "latency_ms": round((perf_counter() - started) * 1000, 2),
            "estimated_cost_usd": 0.0,
            "done": result.get("done"),
        }
        content = result.get("message", {}).get("content")
        if not isinstance(content, str):
            raise RuntimeError("Ollama response did not contain message.content")
        return content
