"""A small agent: one model, one bash tool, one sandbox. Every call is metered.

The model's API calls leave from this process; the commands it writes run in the
sandbox, which has no network.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from benchmarks.scraper_repair.bench import Sandbox, Task

MAX_TURNS = 60
MAX_TOKENS = 64_000
MAX_OUTPUT_CHARS = 20_000

SYSTEM = """\
You are the repair job for a set of web scrapers, in a Python repository at
/work. Each scraper reads one US state's list of WARN notices: the notices
employers must file before a large layoff or closure. The message you get is the
job's report. It says what was seen, not why.

Each bash command runs in a fresh shell that starts in /work, as a user who can
edit the files there. There is no network access. python, pytest and rg are
installed, with the project's dependencies.

- Each state's scraper is warn_v2/scrapers/states/<xx>.py. Its tests are in
  tests/test_<xx>.py and its saved samples in warn_v2/scrapers/fixtures/<xx>/.
- Shared helpers are in warn_v2/scrapers/_helpers.py.
- incident/ holds what the state serves today. If it has a responses.json, run
  fetch() against those saved responses with incident/replay.py; its docstring
  shows how. An address that wasn't saved answers 404.

Words in a report:

- VALIDATE: the scraper ran. ok=True only means the row count is in range and
  the required fields are filled.
- FETCH_FAILED, PARSE_RAISED: fetch() or parse() raised.
- SILENT: every run succeeds, but the state has sent no new notice for longer
  than is normal for it.
- CHECK: a data check found something that looks wrong.

What a working scraper does:

- fetch() returns the state's current data. States rename, move and re-upload
  files without warning, and often leave an out-of-date copy answering at the
  old address. So find the current file the way a visitor would, and expect the
  next name or address to be different again.
- parse() returns one row for every notice in the file, with every field the
  file gives for it. A typing mistake in a cell is no reason to lose a notice:
  use the value that was evidently meant. Layouts that parsed before still parse.
- closure_type carries the state's words for closure or layoff, in a form that
  warn_v2/closure.py can sort into a category.
- source_url is an address where a reader finds that notice.
- ScrapeFailed means the state's site didn't give us the data; ParseFailed means
  it did and we can't read it. Old or partial data is never returned as if it
  were current.

Find the cause, fix the scraper, and check the result yourself. Keep the change
small. Existing tests must keep passing, except one that asserts the broken
behaviour itself. Your fix is graded by tests you can't see, on warn_v2/ code
only. Nobody can answer questions; when you are done, reply with a one-paragraph
summary.
"""


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    cache_write: float
    cache_read: float
    output: float


# https://platform.claude.com/docs/en/about-claude/pricing, read 2026-12-31.
PRICES = {
    "claude-opus-5-6": Price(4, 5, 0.20, 20),
    "claude-sonnet-5-6": Price(2, 2.5, 0.10, 10),
    "claude-haiku-5-5": Price(0.10, 0.125, 0.01, 0.50),
}
# Haiku 5.5 charges more for a request whose prompt is over 100K tokens.
LONG_PROMPT = 100_000
LONG_PRICES = {"claude-haiku-5-5": Price(0.50, 0.625, 0.05, 2.50)}


def cost(model: str, usage: Any) -> float:
    written = usage.cache_creation_input_tokens or 0
    read = usage.cache_read_input_tokens or 0
    price = PRICES[model]
    if usage.input_tokens + written + read > LONG_PROMPT:
        price = LONG_PRICES.get(model, price)
    return (
        usage.input_tokens * price.input + written * price.cache_write
        + read * price.cache_read + usage.output_tokens * price.output
    ) / 1e6


@dataclass
class Budget:
    """Shared by a whole batch. Checked before each request, so the last one can
    go over by its own cost."""

    limit: float
    spent: float = 0.0

    @property
    def left(self) -> float:
        return self.limit - self.spent


def clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text or "(no output)"
    half = MAX_OUTPUT_CHARS // 2
    return f"{text[:half]}\n[... {len(text) - 2 * half} characters cut ...]\n{text[-half:]}"


def _run_tool(box: Sandbox, tool_input: dict) -> tuple[str, bool]:
    if tool_input.get("restart"):
        return "Every command already starts a fresh shell.", False
    command = tool_input.get("command")
    if not isinstance(command, str):
        return "bash needs a command string", True
    code, output = box.bash(command)
    return clip(output) + (f"\n[exit code {code}]" if code else ""), code != 0


def solve(task: Task, box: Sandbox, model: str, effort: str, budget: Budget,
          client: Any = None) -> dict:
    """Run one attempt. No model fallback: a refusal is recorded as a refusal."""
    import anthropic

    if model not in PRICES:
        raise SystemExit(f"no price for {model}; add it to PRICES first")
    client = client or anthropic.Anthropic()
    messages: list[dict] = [{"role": "user", "content": task.issue}]
    tokens = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    spent, turns, stop = 0.0, 0, "max_turns"
    started = time.monotonic()

    while turns < MAX_TURNS:
        if budget.left <= 0:
            stop = "budget"
            break
        try:
            with client.messages.stream(
                model=model,
                max_tokens=MAX_TOKENS,
                system=SYSTEM,
                thinking={"type": "adaptive"},
                output_config={"effort": effort},
                cache_control={"type": "ephemeral"},
                tools=[{"type": "bash_20250124", "name": "bash"}],
                messages=messages,
            ) as stream:
                reply = stream.get_final_message()
        except anthropic.APIError as e:
            stop = f"api_error: {type(e).__name__}"
            break
        turns += 1
        usage = reply.usage
        tokens["input"] += usage.input_tokens
        tokens["cache_write"] += usage.cache_creation_input_tokens or 0
        tokens["cache_read"] += usage.cache_read_input_tokens or 0
        tokens["output"] += usage.output_tokens
        usd = cost(model, usage)
        spent += usd
        budget.spent += usd
        content = [b.model_dump(exclude_none=True) for b in reply.content]
        messages.append({"role": "assistant", "content": content})
        if reply.stop_reason != "tool_use":
            stop = reply.stop_reason
            break
        results = []
        for block in reply.content:
            if block.type == "tool_use":
                output, failed = _run_tool(box, block.input)
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": output, "is_error": failed})
        messages.append({"role": "user", "content": results})

    return {"task": task.id, "model": model, "effort": effort, "stop": stop, "turns": turns,
            "seconds": round(time.monotonic() - started, 1), "usd": round(spent, 6),
            "tokens": tokens, "messages": messages}
