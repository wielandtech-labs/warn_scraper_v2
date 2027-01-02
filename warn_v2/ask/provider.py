"""Who runs the model. Switching is one setting, ASK_PROVIDER (chart: ``ask.provider``).

DeepSeek serves the same Messages API at its own address, so both go through the
``anthropic`` client and the same loop. Before switching, name the new company in
the privacy policy and run the evaluation on it: see docs/operations.md.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from warn_v2.observability import tracing


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens, which is also millionths of a dollar per token."""

    input: float
    cache_write: float
    cache_read: float
    output: float


@dataclass(frozen=True)
class Provider:
    name: str
    key_env: str
    base_url: str
    model: str  # the default; ASK_MODEL names another of ``prices``
    prices: Mapping[str, Price]
    extras: Mapping[str, Any]  # request fields that only this provider takes
    attempts: int = 1  # models that can bill for one request


# https://platform.claude.com/docs/en/about-claude/pricing, checked 2027-01-01.
# The two older models are only what a declined request falls back to.
CLAUDE = Provider(
    name="claude",
    key_env="ASK_CLAUDE_API_KEY",
    base_url="https://api.anthropic.com",
    model="claude-sonnet-5-6",
    prices={
        "claude-sonnet-5-6": Price(2, 2.5, 0.1, 10),
        "claude-sonnet-5-5": Price(2, 2.5, 0.1, 10),
        "claude-sonnet-5": Price(2, 2.5, 0.2, 10),
    },
    extras={
        "cache_control": {"type": "ephemeral"},
        # The safety filter can decline a harmless question; another model then answers.
        "betas": ["server-side-fallback-2026-07-01"],
        "fallbacks": "default",
    },
    attempts=2,
)

# https://api-docs.deepseek.com/quick_start/pricing, checked 2027-01-01. These are
# the peak prices; the rest of the day costs half, so we count too much, never too
# little. It caches by itself and doesn't bill for that.
DEEPSEEK = Provider(
    name="deepseek",
    key_env="ASK_DEEPSEEK_API_KEY",
    base_url="https://api.deepseek.com/anthropic",
    model="deepseek-flash",
    prices={
        "deepseek-flash": Price(0.3, 0.3, 0.006, 1.2),
        "deepseek-v4-pro": Price(1.32, 1.32, 0.044, 3.96),
    },
    extras={},
)

PROVIDERS = {p.name: p for p in (CLAUDE, DEEPSEEK)}


@dataclass
class Usage:
    requests: int = 0
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    microusd: int = 0

    def add(self, other: Usage) -> None:
        for field in vars(self):
            setattr(self, field, getattr(self, field) + getattr(other, field))


class Model:
    """One model at one provider."""

    def __init__(self, provider: Provider, model: str, client: Any) -> None:
        self.provider = provider
        self.name = model
        self._client = client

    def send(self, *, timeout: float, **request: Any) -> Any:
        """Raises the ``anthropic`` client's errors."""
        client = self._client.with_options(timeout=timeout)
        request = {"model": self.name, "output_config": {"effort": "medium"}, **request}
        with tracing.model_call(self.provider.name, self.name) as span:
            if self.provider.extras:
                response = client.beta.messages.create(**request, **self.provider.extras)
            else:
                response = client.messages.create(**request)
            used = self.usage(response)
            tracing.model_result(
                span, usd=used.microusd / 1e6, outcome=response.stop_reason,
                input_tokens=(
                    used.input_tokens + used.cache_write_tokens + used.cache_read_tokens),
                output_tokens=used.output_tokens)
        return response

    def most(self, characters: int, max_tokens: int) -> int:
        """The most that a request can cost, in millionths of a dollar. Text takes
        3 to 4 characters a token and numbers fewer, so 2 leaves room."""
        price = self.provider.prices[self.name]
        once = characters / 2 * price.cache_write + max_tokens * price.output
        return round(once * self.provider.attempts)

    def usage(self, response: Any) -> Usage:
        """What the response used and cost, a declined attempt included."""
        usage = Usage(requests=1)
        # With a fallback, the totals cover only the attempt that answered.
        for part in getattr(response.usage, "iterations", None) or [response.usage]:
            name = getattr(part, "model", None) or response.model
            # It may report a version name that isn't in our list.
            price = self.provider.prices.get(name) or self.provider.prices[self.name]
            fresh, written = part.input_tokens, part.cache_creation_input_tokens or 0
            read, out = part.cache_read_input_tokens or 0, part.output_tokens
            usage.add(Usage(0, fresh, written, read, out, round(
                fresh * price.input + written * price.cache_write
                + read * price.cache_read + out * price.output)))
        return usage


def from_env() -> Model | None:
    """None when the feature is off: no provider set, or no key for it."""
    name = os.environ.get("ASK_PROVIDER", "")
    if not name:
        return None
    provider = PROVIDERS[name]
    key = os.environ.get(provider.key_env)
    if not key:
        return None
    model = os.environ.get("ASK_MODEL") or provider.model
    if model not in provider.prices:
        raise ValueError(f"ASK_MODEL={model!r}: no price for it in warn_v2.ask.provider")
    import anthropic

    # No retries of its own: each try has to fit the budget, see ``answer``.
    return Model(provider, model, anthropic.Anthropic(
        api_key=key, base_url=provider.base_url, max_retries=0))
