"""Score the evidence search on our labelled questions. Only reads the database.

    python -m benchmarks.evidence.run --database-url postgresql+psycopg://... --model-dir DIR
"""
from __future__ import annotations

import json
import math
import statistics
import time
from datetime import date
from pathlib import Path

import click
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from warn_v2.db.models import Company, CompanyArticle, EvidencePassage, Notice
from warn_v2.evidence.search import search_evidence
from warn_v2.evidence.vectors import Embedder
from warn_v2.news.relevance import story_key

QUESTIONS = Path(__file__).with_name("questions.json")
TOP = 10
_ROOT = func.coalesce(Company.canonical_company_id, Company.id)


class Keys:
    """What counts as one result: a story whatever sites ran it, an SEC report,
    or a letter's text whatever sites it was filed for."""

    def __init__(self, session: Session) -> None:
        self._articles = {
            a: f"s{a}" if source == "sec" else f"{root}|{story_key(title)}"
            for a, source, root, title in session.execute(
                select(CompanyArticle.id, CompanyArticle.source, _ROOT, CompanyArticle.title)
                .join(Company, Company.id == CompanyArticle.company_id))
        }
        letters: dict[str, tuple[str, list[str]]] = {}
        for notice, owner, employer, text in session.execute(
            select(Notice.notice_id, _ROOT, Notice.employer, EvidencePassage.text)
            .join(EvidencePassage, EvidencePassage.notice_id == Notice.notice_id)
            .outerjoin(Company, Company.id == Notice.company_id)
            .order_by(Notice.notice_id, EvidencePassage.position)
        ):
            letters.setdefault(notice, (str(owner or employer), []))[1].append(text)
        self._letters = {n: f"{who}|{' '.join(texts)}" for n, (who, texts) in letters.items()}

    def of(self, ref: str) -> str | None:
        """``ref`` is a letter and an id: a headline, s SEC report, n notice."""
        return self._letters.get(ref[1:]) if ref[0] == "n" else self._articles.get(int(ref[1:]))


def score(found: list[str], grades: dict[str, int]) -> dict[str, float]:
    gain = [2 ** grades.get(k, 0) - 1 for k in found]
    ideal = sorted((2 ** g - 1 for g in grades.values()), reverse=True)[:TOP]
    relevant = sum(g > 0 for g in grades.values())

    def dcg(gains: list[int]) -> float:
        return sum(g / math.log2(i + 2) for i, g in enumerate(gains))

    return {
        "nDCG@10": dcg(gain) / dcg(ideal),
        "recall@10": sum(g > 0 for g in gain) / min(TOP, relevant),
        "first": float(bool(found) and grades.get(found[0], 0) == 2),
        "nothing": float(not any(gain)),
    }


@click.command()
@click.option("--database-url", required=True)
@click.option("--model-dir", type=click.Path(path_type=Path), default=None)
def main(database_url: str, model_dir: Path | None) -> None:
    questions = json.loads(QUESTIONS.read_text())
    embedder = Embedder(model_dir)
    with Session(create_engine(database_url)) as session:
        keys = Keys(session)
        for method in ("words", "meaning"):
            scores: dict[str, list[dict[str, float]]] = {}
            seconds, unjudged, gone = [], 0, 0
            for q in questions:
                filters = {k: date.fromisoformat(v) if k in ("after", "before") else v
                           for k, v in q["filter"].items()}
                started = time.monotonic()
                meaning = embedder.question(q["q"]) if method == "meaning" else None
                hits = search_evidence(session, q["q"], meaning=meaning, limit=5 * TOP, **filters)
                seconds.append(time.monotonic() - started)
                refs = [f"n{h.notice_id}" if h.notice_id else f"a{h.article_id}" for h in hits]
                found = list(dict.fromkeys(k for r in refs if (k := keys.of(r))))[:TOP]
                grades: dict[str, int] = {}
                for ref, grade in q["grades"].items():
                    if (key := keys.of(ref)) is None:
                        gone += 1
                    else:
                        grades[key] = max(grades.get(key, 0), grade)
                if q["kind"] == "none" or not any(grades.values()):
                    continue  # nothing to find, so nothing to score
                unjudged += sum(k not in grades for k in found)
                s = score(found, grades)
                for kind in ("all", q["kind"]):
                    scores.setdefault(kind, []).append(s)
            click.echo(f"{method}: median {statistics.median(seconds) * 1000:.0f} ms, "
                       f"{unjudged} results without a grade, {gone} graded ones gone")
            for kind, rows in scores.items():
                means = "  ".join(f"{m} {statistics.mean(r[m] for r in rows):.3f}"
                                  for m in rows[0])
                click.echo(f"  {kind:6} {len(rows):3}  {means}")


if __name__ == "__main__":
    main()
