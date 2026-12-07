"""Real OpenRouter models for spikes, with a cost meter.

The key is read from ~/Desktop/terminalapp/.env into this process only; it is never
exported to the environment, so child processes (docker, node) can't inherit it.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from dotenv import dotenv_values
from langchain_core.callbacks import BaseCallbackHandler
from langchain_openrouter import ChatOpenRouter

_ENV = Path.home() / "Desktop" / "terminalapp" / ".env"
_KEY = dotenv_values(_ENV).get("OPENROUTER_API_KEY")
assert _KEY, f"OPENROUTER_API_KEY missing in {_ENV}"

_PRICES: dict[str, tuple[float, float, float]] = {}  # $/token: input, output, cache read


def _load_prices() -> None:
    cache = Path(__file__).with_name(".models.json")
    if not cache.exists() or time.time() - cache.stat().st_mtime > 86400:
        import urllib.request
        cache.write_bytes(urllib.request.urlopen("https://openrouter.ai/api/v1/models").read())
    for m in json.loads(cache.read_text())["data"]:
        p = m["pricing"]
        _PRICES[m["id"]] = (float(p["prompt"]), float(p["completion"]), float(p.get("input_cache_read") or p["prompt"]))


class CostMeter(BaseCallbackHandler):
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def on_llm_end(self, response, **kwargs) -> None:
        for gens in response.generations:
            for g in gens:
                msg = getattr(g, "message", None)
                um = getattr(msg, "usage_metadata", None) or {}
                model = (getattr(msg, "response_metadata", {}) or {}).get("model_name", "?")
                cached = (um.get("input_token_details") or {}).get("cache_read") or 0
                inp, out = um.get("input_tokens", 0), um.get("output_tokens", 0)
                base = model.split(":")[0]
                pi, po, pc = _PRICES.get(base, _PRICES.get(_strip_date(base), (0, 0, 0)))
                cost = (inp - cached) * pi + cached * pc + out * po
                self.rows.append({"model": model, "in": inp, "cached": cached, "out": out, "usd": cost})

    @property
    def total(self) -> float:
        return sum(r["usd"] for r in self.rows)


def _strip_date(model_id: str) -> str:
    parts = model_id.rsplit("-", 1)
    return parts[0] if len(parts) == 2 and parts[1].isdigit() else model_id


METER = CostMeter()


def model(name: str, **kw) -> ChatOpenRouter:
    if not _PRICES:
        _load_prices()
    return ChatOpenRouter(model_name=name, openrouter_api_key=_KEY, callbacks=[METER], max_retries=2, **kw)
