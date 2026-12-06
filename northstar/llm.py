"""The only place the pilot talks to a language model.

Two jobs, both language work: turn a ticket into a fixed form (small model), and write a reply
from a decision that code has already made (small model for simple cases, stronger model for
hard ones). The model never chooses or runs an action.

Every call is metered: tokens, cost and seconds per ticket, and a hard spend limit for a run.
With no API key (or NORTHSTAR_OFFLINE=1) `available()` is False and callers fall back to
deterministic code, so the rules, tests and demo still run.
"""

from __future__ import annotations

import contextvars
import json
import os
import time
from dataclasses import dataclass, field

from northstar import config

# US$ per million tokens (input, output). Anthropic list prices checked 2026-12-06.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}


class BudgetExceeded(RuntimeError):
    pass


class ModelRefused(RuntimeError):
    pass


@dataclass
class Meter:
    """Token, cost and time totals for one ticket (or one eval run)."""

    calls: list[dict] = field(default_factory=list)

    def add(self, purpose: str, model: str, usage, seconds: float) -> float:
        p_in, p_out = PRICES.get(model, PRICES["claude-sonnet-5-5"])
        tokens_in = getattr(usage, "input_tokens", 0) or 0
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        tokens_out = getattr(usage, "output_tokens", 0) or 0
        cost = (tokens_in * p_in + cache_read * p_in * 0.1 + cache_write * p_in * 1.25 + tokens_out * p_out) / 1_000_000
        self.calls.append({
            "purpose": purpose, "model": model, "tokens_in": tokens_in + cache_read + cache_write,
            "tokens_out": tokens_out, "cost_usd": round(cost, 6), "seconds": round(seconds, 2),
        })
        return cost

    @property
    def cost_usd(self) -> float:
        return round(sum(c["cost_usd"] for c in self.calls), 6)

    @property
    def tokens(self) -> int:
        return sum(c["tokens_in"] + c["tokens_out"] for c in self.calls)

    @property
    def seconds(self) -> float:
        return round(sum(c["seconds"] for c in self.calls), 2)


_meter: contextvars.ContextVar[Meter | None] = contextvars.ContextVar("northstar_meter", default=None)
_run_spend = {"usd": 0.0}
_client = None


def use_meter(meter: Meter):
    return _meter.set(meter)


def run_spend_usd() -> float:
    return round(_run_spend["usd"], 4)


def available() -> bool:
    if os.environ.get("NORTHSTAR_OFFLINE", "").lower() in ("1", "true", "yes"):
        return False
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def _get_client():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.Anthropic(max_retries=3, timeout=120.0)
    return _client


def _create(purpose: str, model: str, system: str, user: str, output_config: dict, max_tokens: int):
    if _run_spend["usd"] >= config.BUDGET_USD:
        raise BudgetExceeded(f"Spend limit of ${config.BUDGET_USD:.2f} reached; no further model calls in this run.")
    t0 = time.perf_counter()
    response = _get_client().messages.create(
        model=model,
        max_tokens=max_tokens,
        # the system prompt is identical on every ticket, so it is cached
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user}],
        output_config=output_config,
    )
    seconds = time.perf_counter() - t0
    meter = _meter.get()
    cost = (meter or Meter()).add(purpose, model, response.usage, seconds)
    _run_spend["usd"] += cost
    if response.stop_reason == "refusal":
        raise ModelRefused(f"{model} declined this request ({purpose}).")
    text = next((b.text for b in response.content if b.type == "text"), "")
    if not text:
        raise ModelRefused(f"{model} returned no text ({purpose}); stop_reason={response.stop_reason}.")
    return text


def json_call(purpose: str, model: str, system: str, user: str, schema: dict, *, effort: str = "low", max_tokens: int = 4000) -> dict:
    """One call whose answer must be JSON matching `schema` (structured outputs)."""
    text = _create(purpose, model, system, user,
                   {"effort": effort, "format": {"type": "json_schema", "schema": schema}}, max_tokens)
    return json.loads(text)


def text_call(purpose: str, model: str, system: str, user: str, *, effort: str = "low", max_tokens: int = 4000) -> str:
    return _create(purpose, model, system, user, {"effort": effort}, max_tokens).strip()
