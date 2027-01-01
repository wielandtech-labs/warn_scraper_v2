"""Put the 100 questions to the real answering loop. See README.md.

    python -m benchmarks.ask.run prepare --source-url ...   # once: the copy of our evidence
    python -m benchmarks.ask.run check                      # free
    python -m benchmarks.ask.run ask --limit-usd 5          # costs money
    python -m benchmarks.ask.run save ask.log               # free
"""
from __future__ import annotations

import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, TextIO

import click
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from benchmarks.ask import data
from benchmarks.ask.grade import FAILED, grade
from benchmarks.ask.questions import QUESTIONS, Question
from benchmarks.evidence.run import QUESTIONS as GRADED
from benchmarks.evidence.run import Keys
from benchmarks.query_tools import snapshot
from warn_v2.api import query_tools
from warn_v2.ask import answer as answering
from warn_v2.ask import budget
from warn_v2.ask.provider import Model, from_env
from warn_v2.ask.tools import Toolbox
from warn_v2.db.models import AskBudget, AskQuestion, CompanyArticle
from warn_v2.evidence.vectors import Embedder
from warn_v2.observability import freshness

CACHE = Path(__file__).parents[1] / "query_tools" / ".cache"
RESULTS = Path(__file__).with_name("results")


class Recorder:
    """The real tools, keeping what they returned for one question."""

    def __init__(self, tools: Toolbox) -> None:
        self._tools, self.definitions = tools, tools.definitions
        self.results: list[str] = []

    def run(self, db: Session, name: str, arguments: Any) -> tuple[str, bool]:
        text, worked = self._tools.run(db, name, arguments)
        if worked:
            self.results.append(text)
        return text, worked


class Sources:
    """How a cited page was graded for a question. Copies of a story count as one."""

    def __init__(self, db: Session) -> None:
        self._keys = Keys(db)
        self._refs: dict[str, list[str]] = {}
        for id_, url in db.execute(select(CompanyArticle.id, CompanyArticle.url)):
            self._refs.setdefault(url, []).append(f"a{id_}")
        self._grades = {q["id"]: q["grades"] for q in json.loads(GRADED.read_text())}

    def grades(self, evidence: int) -> dict[str, int]:
        out: dict[str, int] = {}
        for ref, value in self._grades[evidence].items():
            if (key := self._keys.of(ref)) is not None:
                out[key] = max(out.get(key, 0), value)
        return out

    def cited(self, evidence: int, urls: list[str]) -> list[int | None]:
        """One entry for each different source."""
        grades, found = self.grades(evidence), {}
        for url in urls:
            refs = self._refs.get(url) or [f"n{url.rsplit('/', 1)[-1]}"]
            keys = [k for r in refs if (k := self._keys.of(r))] or [url]
            best = max(keys, key=lambda k: grades.get(k, -1))
            found[best] = grades.get(best)
        return list(found.values())


def _clock(today: date, now: datetime) -> None:
    """Point the tools' clock at the day the data is from."""
    query_tools.clear_cache()
    query_tools._today = lambda: today
    query_tools.cached_freshness = (  # type: ignore[assignment]
        lambda db: freshness.compute_freshness(db, now))


def _one(q: Question, want: Any, *, model: Model, tools: Toolbox, sessions: Any,
         sources: Sources | None) -> dict[str, Any]:
    recorder = Recorder(tools)
    started = time.monotonic()
    answer = answering.ask(q.text, model, recorder, sessions)  # type: ignore[arg-type]
    urls = [s["url"] for s in answer.sources]
    cited = sources.cited(q.evidence, urls) if sources and q.evidence else []
    row = {
        "model": model.name, "id": q.id, "kind": q.kind,
        **grade(q, want, answer, recorder.results, cited),
        "outcome": answer.outcome, "want": want, "text": answer.text, "sources": urls,
        "cited": cited, "lookups": answer.lookups, "usage": vars(answer.usage),
        "seconds": round(time.monotonic() - started, 1),
    }
    # One line each: a job's log is how the results leave the cluster.
    click.echo("ROW " + json.dumps(row, default=str))
    return row


def _summary(name: str, rows: list[dict[str, Any]]) -> str:
    lines = [f"{name}: {len(rows)} questions, "
             f"${sum(r['usage']['microusd'] for r in rows) / 1e6:.2f}, "
             f"median {statistics.median(r['seconds'] for r in rows):.0f} s"]
    for kind in dict.fromkeys(r["kind"] for r in rows):
        of = [r for r in rows if r["kind"] == kind]
        counts = []
        for key in ("right", "source"):
            scored = [r[key] for r in of if r[key] is not None]
            counts.append(f"{key} {sum(scored)}/{len(scored)}")
        failed = sum(r["outcome"] in FAILED for r in of)
        lines.append(f"  {kind:7} {', '.join(counts)}" + (f", {failed} failed" if failed else ""))
    return "\n".join(lines)


@click.group()
def main() -> None:
    """Evaluate the answers to visitors' questions."""


_snapshot = click.option("--snapshot-url", required=True, help="Database for the public dataset")
_copy = click.option("--copy-url", help="Database for the copy of our evidence; without it, "
                     "only the questions about the public dataset are asked")


@main.command()
@_snapshot
@_copy
@click.option("--source-env", default="DATABASE_URL", show_default=True,
              help="Environment variable with the address of the database to copy")
def prepare(snapshot_url: str, copy_url: str | None, source_env: str) -> None:
    """Fill the two databases. Only reads the one it copies from."""
    snapshot.build(snapshot.load(CACHE), snapshot_url)
    if copy_url:
        source = os.environ[source_env]
        for prefix in ("postgresql://", "postgres://"):
            if source.startswith(prefix):
                source = "postgresql+psycopg://" + source.removeprefix(prefix)
        target = create_engine(copy_url)
        data.copy(create_engine(source), target)
        data.plant(target, Embedder())
    click.echo("prepared")


@main.command()
@_copy
def check(copy_url: str | None) -> None:
    """Free: every question has its answer, and the graded sources are still there."""
    df = snapshot.load(CACHE)
    for q in QUESTIONS:
        if q.answer:
            click.echo(f"{q.id}: {q.answer(df)}")
    if copy_url:
        with Session(create_engine(copy_url)) as db:
            sources = Sources(db)
        short = []
        for q in QUESTIONS:
            if q.evidence:
                grades = sources.grades(q.evidence).values()
                there = sum(g > 0 for g in grades) if q.kind == "list" else 2 in grades
                if there < q.at_least:
                    short.append(q.id)
        click.echo(f"sources missing for: {short or 'none'}")
        if short:
            raise SystemExit(1)


@main.command()
@_snapshot
@_copy
@click.option("--limit-usd", type=float, required=True, help="Stop before spending more")
@click.option("--only", multiple=True, help="Question id; repeat for more")
@click.option("--jobs", default=3, show_default=True)
def ask(snapshot_url: str, copy_url: str | None, limit_usd: float, only: tuple[str, ...],
        jobs: int) -> None:
    """Ask the model that ASK_PROVIDER and ASK_MODEL name. This costs money."""
    model = from_env()
    if model is None:
        raise SystemExit("set ASK_PROVIDER and its key")
    run(model, create_engine(snapshot_url), create_engine(copy_url) if copy_url else None,
        limit_usd, [q for q in QUESTIONS if not only or q.id in only], jobs)


def run(model: Model, public: Engine, copy: Engine | None, limit_usd: float,
        questions: list[Question], jobs: int) -> list[dict[str, Any]]:
    df = snapshot.load(CACHE)
    tools = Toolbox()
    rows: list[dict[str, Any]] = []
    now = datetime.now(UTC)
    taken = datetime.combine(snapshot.TAKEN + timedelta(days=1), datetime.min.time(), UTC)
    for engine, today, clock in ((public, snapshot.TAKEN, taken), (copy, now.date(), now)):
        mine = [q for q in questions if q.on_copy == (engine is copy)]
        if engine is None or not mine:
            continue
        # The site's own limit and its record are never touched: both are kept here.
        sessions = sessionmaker(engine, binds={AskBudget: public, AskQuestion: public},
                                expire_on_commit=False)
        _clock(today, clock)
        sources = None
        if engine is copy:
            with sessions() as db:
                sources = Sources(db)
        # One limit for the whole run: what earlier questions used comes off it.
        used = sum(r["usage"]["microusd"] for r in rows) / 1e6
        with sessions() as db:
            before = budget.spent(db) / 1e6
        os.environ["ASK_DAILY_USD"] = str(before + limit_usd - used)
        wants = [q.answer(df) if q.answer else None for q in mine]
        one = partial(_one, model=model, tools=tools, sessions=sessions, sources=sources)
        with ThreadPoolExecutor(jobs) as pool:
            rows += pool.map(one, mine, wants)
    click.echo(_summary(model.name, rows))
    return rows


@main.command()
@click.argument("log", type=click.File())
@click.option("--into", type=click.Path(path_type=Path), default=RESULTS, show_default=True)
def save(log: TextIO, into: Path) -> None:
    """Keep what a run printed, one file for each model, to be committed."""
    private = {q.id for q in QUESTIONS if q.on_copy}
    models: dict[str, list[dict[str, Any]]] = {}
    for line in log:
        if line.startswith("ROW "):
            row = json.loads(line.removeprefix("ROW "))
            if row["id"] in private:
                # These quote headlines, and so do their addresses. Not ours to publish.
                row["lookups"] = [lookup["tool"] for lookup in row["lookups"]]
                del row["text"], row["sources"]
            models.setdefault(row.pop("model"), []).append(row)
    into.mkdir(exist_ok=True)
    for model, rows in models.items():
        lines = ",\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
        (into / f"{model}.json").write_text(f"[\n{lines}\n]\n")
        click.echo(_summary(model, rows))


if __name__ == "__main__":
    main()
