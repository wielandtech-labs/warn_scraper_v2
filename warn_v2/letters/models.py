"""The models that can read a letter. Both get the same prompt and schema."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from warn_v2.letters.facts import SYSTEM, Answer, user_prompt
from warn_v2.observability import tracing


@dataclass
class Reading:
    answer: Answer | None  # None: no usable answer, which counts as abstaining
    input_tokens: int = 0
    output_tokens: int = 0
    problem: str = ""


class Model(Protocol):
    @property
    def name(self) -> str: ...

    def read(self, text: str, state: str) -> Reading: ...


def _parse(content: str) -> Answer | None:
    """The answer, without its job titles when it was cut off inside that list
    (the last field: a list of hundreds, or a model repeating itself)."""
    head, found, _ = content.partition('"job_titles"')
    for text in (content, head + '"job_titles": []}' if found else ""):
        try:
            return Answer.model_validate_json(text)
        except ValidationError:
            continue
    return None


class Ollama:
    def __init__(self, url: str, model: str, client: httpx.Client | None = None) -> None:
        self.name = model
        self._url = url.rstrip("/") + "/api/chat"
        self._client = client or httpx.Client(timeout=300)  # the first call loads the model

    def read(self, text: str, state: str) -> Reading:
        """Raises httpx.HTTPError when Ollama is not available."""
        with tracing.model_call("ollama", self.name) as span:
            resp = self._client.post(self._url, json={
                "model": self.name,
                "stream": False,
                "think": False,
                "format": Answer.model_json_schema(),
                "options": {"temperature": 0, "num_ctx": 16384, "num_predict": 3000},
                "messages": [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": user_prompt(text, state)},
                ],
            })
            resp.raise_for_status()
            body = resp.json()
            tracing.model_result(
                span, usd=0, outcome=str(body.get("done_reason")),  # our own GPU
                input_tokens=body.get("prompt_eval_count", 0),
                output_tokens=body.get("eval_count", 0))
        answer = _parse(body.get("message", {}).get("content", ""))
        return Reading(answer, body.get("prompt_eval_count", 0), body.get("eval_count", 0),
                       "" if answer else f"no usable answer ({body.get('done_reason')})")


class Claude:
    """Needs the ``anthropic`` client's usual credentials. Every call is billed."""

    def __init__(self, model: str, client: Any = None) -> None:
        import anthropic

        self.name = model
        self._client: Any = client or anthropic.Anthropic()

    def read(self, text: str, state: str) -> Reading:
        # Not at the top: evaluate imports this module.
        from warn_v2.letters.evaluate import PRICES

        with tracing.model_call("anthropic", self.name) as span:
            # No fallback model on a refusal: the evaluation is of this one.
            resp = self._client.messages.create(
                model=self.name,
                max_tokens=16000,
                system=SYSTEM,
                messages=[{"role": "user", "content": user_prompt(text, state)}],
                output_config={
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": Answer.model_json_schema()},
                },
            )
            used, price = resp.usage, PRICES.get(self.name)
            tracing.model_result(
                span, outcome=resp.stop_reason,
                input_tokens=used.input_tokens, output_tokens=used.output_tokens,
                usd=(used.input_tokens * price[0] + used.output_tokens * price[1]) / 1e6
                if price else None)
        answer = None
        if resp.stop_reason == "end_turn":
            texts = [b.text for b in resp.content if b.type == "text"]
            answer = _parse(texts[-1]) if texts else None
        return Reading(answer, resp.usage.input_tokens, resp.usage.output_tokens,
                       "" if answer else f"no usable answer ({resp.stop_reason})")
