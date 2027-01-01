"""Can a model answer layoff questions with our MCP server? See README.md.

    uv run python -m benchmarks.query_tools.run validate
    uv run python -m benchmarks.query_tools.run ask --model claude-sonnet-5-6
    uv run python -m benchmarks.query_tools.run report
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import click
import uvicorn
from sqlalchemy.orm import sessionmaker

from benchmarks.query_tools import snapshot
from benchmarks.query_tools.grade import as_kwargs, grade
from benchmarks.query_tools.questions import QUESTIONS, Question
from warn_v2.api import query_tools
from warn_v2.db import session as db_session
from warn_v2.observability import freshness

HERE = Path(__file__).parent
RESULTS = HERE / "results"
REPORT = HERE.parents[1] / "docs" / "evals" / "query-tools.md"

# One database per run, so that runs can go side by side. Removed at exit.
_TMP = tempfile.TemporaryDirectory(prefix="query-tools-")

SYSTEM = """\
Answer the question about US layoff notices using the warn-index tools. \
Today is {today}.

Put only the answer itself in `answer`: a plain number without separators, a \
name exactly as the tool gives it, a two-letter state code, a year as YYYY, a \
month as YYYY-MM, or a date as YYYY-MM-DD. If the tools can't answer the \
question, set can_answer to false and answer to an empty string. Never guess. \
Put the page you would cite in source_url, or an empty string if there is none."""

ANSWER = {
    "type": "object",
    "properties": {
        "can_answer": {"type": "boolean"},
        "answer": {"type": "string"},
        "source_url": {"type": "string"},
    },
    "required": ["can_answer", "answer", "source_url"],
    "additionalProperties": False,
}


def _prepare(cache: Path, database_url: str | None) -> dict[str, Any]:
    """Point the app at the snapshot, with its clock at the day it was taken."""
    df = snapshot.load(cache)
    expected = {q.id: q.answer(df) for q in QUESTIONS}
    if database_url is None:
        database_url = f"sqlite:///{_TMP.name}/snapshot.db"
    engine = snapshot.build(df, database_url)
    db_session._engine = engine
    db_session._session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    now = datetime.combine(snapshot.TAKEN + timedelta(days=1), datetime.min.time(), UTC)
    query_tools._today = lambda: snapshot.TAKEN
    query_tools.cached_freshness = (  # type: ignore[assignment]
        lambda db: freshness.compute_freshness(db, now)
    )
    return expected


@contextmanager
def _server() -> Iterator[str]:
    os.environ["TIMELINE_WARMUP"] = "0"
    from warn_v2.api import app, ratelimit

    ratelimit.ENABLED = False
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        if not thread.is_alive():
            raise SystemExit("the server did not start")
        time.sleep(0.1)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _ask(q: Question, url: str, model: str, effort: str) -> dict[str, Any]:
    """One question, one fresh Claude Code session with our tools and no others.

    No user settings, project files or memory are loaded."""
    config = {"mcpServers": {"warn-index": {"type": "http", "url": url}}}
    command = [
        "claude", "-p", q.text,
        "--model", model, "--effort", effort,
        "--system-prompt", SYSTEM.format(today=snapshot.TAKEN),
        "--mcp-config", json.dumps(config), "--strict-mcp-config",
        "--tools", "", "--allowedTools", "mcp__warn-index",
        "--setting-sources", "", "--no-session-persistence",
        "--json-schema", json.dumps(ANSWER),
        "--output-format", "stream-json", "--verbose",
    ]
    env = {**os.environ, "ENABLE_TOOL_SEARCH": "false"}
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as empty:
        try:
            proc = subprocess.run(
                command, cwd=empty, env=env, capture_output=True, text=True, timeout=300,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return {"calls": [], "answer": None, "failure": "timeout", "cost_usd": 0,
                    "seconds": 300}
    return {**parse(proc.stdout), "seconds": round(time.monotonic() - started, 1)}


def parse(stream: str) -> dict[str, Any]:
    """The tool calls, final answer and cost in a stream-json transcript."""
    calls: dict[str, dict[str, Any]] = {}
    out: dict[str, Any] = {"answer": None, "failure": "no result", "cost_usd": 0}
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        blocks = (event.get("message") or {}).get("content") or []
        for block in blocks if isinstance(blocks, list) else []:
            name = block.get("name", "")
            if block.get("type") == "tool_use" and name.startswith("mcp__warn-index__"):
                calls[block["id"]] = {
                    "tool": name.removeprefix("mcp__warn-index__"), "args": block["input"],
                    "error": True,  # until its result says otherwise
                }
            elif block.get("type") == "tool_result" and block["tool_use_id"] in calls:
                calls[block["tool_use_id"]]["error"] = bool(block.get("is_error"))
        if event.get("type") == "result":
            answer = event.get("structured_output")
            out = {
                "answer": answer,
                "failure": None if answer else event.get("subtype") or "no answer",
                "cost_usd": event.get("total_cost_usd") or 0,
            }
    return {"calls": list(calls.values()), **out}


@click.group()
def main() -> None:
    """Evaluate the query tools."""


_cache = click.option(
    "--cache", type=click.Path(path_type=Path), default=HERE / ".cache", show_default=True
)


@main.command()
@_cache
@click.option("--database-url", help="An empty database to load instead of SQLite")
def validate(cache: Path, database_url: str | None) -> None:
    """Free: check that the expected call gives the expected answer."""
    expected = _prepare(cache, database_url)
    bad = 0
    slowest = (0.0, "")
    with db_session.get_session_factory()() as db:
        for q in QUESTIONS:
            if q.read is None:
                continue
            started = time.perf_counter()
            result = query_tools.TOOLS[q.calls[0].tool](db, **as_kwargs(q.calls[0]))
            slowest = max(slowest, (time.perf_counter() - started, q.id))
            got = q.read(result.model_dump(mode="json"))
            if got != expected[q.id]:
                bad += 1
                click.echo(f"{q.id}: snapshot says {expected[q.id]!r}, tool says {got!r}")
    checked = sum(q.read is not None for q in QUESTIONS)
    click.echo(f"{checked - bad}/{checked} match; "
               f"{len(QUESTIONS) - checked} have no single call to check")
    click.echo(f"slowest call: {slowest[1]} {slowest[0]:.2f}s")
    if bad:
        raise SystemExit(1)


@main.command()
@_cache
@click.option("--model", required=True)
@click.option("--effort", default="medium", show_default=True)
@click.option("--only", multiple=True, help="Question id; repeat for more")
@click.option("--jobs", default=4, show_default=True)
def ask(cache: Path, model: str, effort: str, only: tuple[str, ...], jobs: int) -> None:
    """Put the questions to a model. Uses your Claude Code login, and its quota."""
    expected = _prepare(cache, None)
    questions = [q for q in QUESTIONS if not only or q.id in only]
    with _server() as url, ThreadPoolExecutor(jobs) as pool:
        attempts = list(pool.map(lambda q: _ask(q, url, model, effort), questions))
    rows = []
    for q, a in zip(questions, attempts, strict=True):
        scores = grade(q, expected[q.id], a["calls"], a["answer"])
        rows.append({"id": q.id, "question": q.text, "expected": expected[q.id], **scores,
                     "got": a})
        if not scores["answer"] or scores["args"] is False:
            click.echo(f"{q.id}: {scores} expected {expected[q.id]!r}, got {json.dumps(a)[:600]}")
    version = subprocess.run(["claude", "--version"], capture_output=True, text=True)
    run = {"model": model, "effort": effort, "date": date.today().isoformat(),
           "client": version.stdout.strip(), "snapshot": snapshot.REVISION, "rows": rows}
    click.echo(_summary(run))
    if not only:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / f"{model}.json").write_text(json.dumps(run, indent=1) + "\n")


def _rate(rows: list[dict], key: str) -> str:
    scored = [r[key] for r in rows if r[key] is not None]
    return f"{sum(scored)}/{len(scored)}" if scored else "n/a"


def _cells(run: dict) -> list[str]:
    rows = run["rows"]
    answerable = [r for r in rows if r["expected"] is not None]
    seconds = sorted(r["got"]["seconds"] for r in rows)
    return [
        _rate(rows, "tool"), _rate(rows, "args"), _rate(answerable, "answer"),
        _rate([r for r in rows if r["expected"] is None], "answer"),
        f"${sum(r['got']['cost_usd'] for r in rows):.2f}", f"{seconds[len(seconds) // 2]:.0f} s",
    ]


def _summary(run: dict) -> str:
    names = ("tool", "args", "answer", "declined", "cost", "median time")
    return f"{run['model']}: " + ", ".join(
        f"{n} {c}" for n, c in zip(names, _cells(run), strict=True)
    )


_REPORT = """\
# Query tools: evaluation

Can a model answer questions about layoffs with the [WARN Index MCP server](../mcp.md)?
{total} questions: {answerable} with an answer in the data and {declined} where the right
answer is to say the data can't tell.

| Model | Right tool | Right arguments | Right answer | Rightly declined | Cost | Median time |
|---|---|---|---|---|---|---|
{table}

Run {date} with Claude Code {client}, effort {effort}, one attempt per question. Made by
`benchmarks/query_tools`; its README says how to repeat it.

## What is measured

- **Right tool, right arguments**: at least one successful call matches a call we listed for
  the question, with every filter and no extra one. A model can get the answer another way
  and still miss here.
- **Right answer**: exactly equal. No partial credit, and no model does the grading.
- **Expected answers** are computed with pandas from the raw snapshot, not with our tools.
  On the same snapshot the tools agree with pandas on all {checked} questions that one call
  can answer.
- **Data**: [our public dataset](https://huggingface.co/datasets/{repo}) at revision
  `{revision}`, taken {taken}.
- **Cost** is what Claude Code reports at API list prices.

## Every miss

{misses}

## Limits

- We wrote the questions knowing the tools. Real ones are vaguer.
- One attempt each: expect a question or two of difference between runs.
- Earlier runs showed that five of our own expected answers were wrong. Detroit's total can be
  worked out. No Ohio notice says whether it is a closure, so 0 was wrong. Kmart, Rite Aid and
  Yellow also filed under other names ("K-Mart", "Rite-Aid", "Yellow Freight"). We corrected
  them and made the tools warn about unlabelled notices, missing years and other spellings. The
  scores above come after those changes, so they are not a test on unseen questions.
- The snapshot has no company ids, so companies here are distinct names, and leaves out the
  industry codes we can't confirm, as the tools do.
"""


def _misses(runs: list[dict]) -> str:
    lines = []
    for run in runs:
        for r in run["rows"]:
            failed = [k for k in ("tool", "args", "answer") if r[k] is False]
            if not failed:
                continue
            answer = r["got"]["answer"] or {}
            said = (answer.get("answer") if answer.get("can_answer") else "can't be answered") \
                if answer else r["got"]["failure"]
            want = "can't be answered" if r["expected"] is None else r["expected"]
            lines.append(f"| {run['model']} | {r['question']} | {', '.join(failed)} "
                         f"| {want} | {said} |")
    if not lines:
        return "None."
    return "\n".join(["| Model | Question | Missed | Expected | Said |", "|---|---|---|---|---|",
                      *lines])


@main.command()
def report() -> None:
    """Write docs/evals/query-tools.md from the saved results."""
    runs = [json.loads(p.read_text()) for p in sorted(RESULTS.glob("*.json"), reverse=True)]
    rows = runs[0]["rows"]
    if any([r["id"] for r in run["rows"]] != [q.id for q in QUESTIONS] for run in runs):
        raise SystemExit("a result file is from another set of questions; run ask again")
    answerable = sum(r["expected"] is not None for r in rows)
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(_REPORT.format(
        total=len(rows), answerable=answerable, declined=len(rows) - answerable,
        table="\n".join(f"| {run['model']} | {' | '.join(_cells(run))} |" for run in runs),
        date=runs[0]["date"], client=runs[0]["client"].split()[0], effort=runs[0]["effort"],
        checked=sum(q.read is not None for q in QUESTIONS), repo=snapshot.REPO,
        revision=snapshot.REVISION[:12], taken=snapshot.TAKEN, misses=_misses(runs),
    ))


if __name__ == "__main__":
    main()
