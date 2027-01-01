"""Search by meaning: each headline and passage as a point, near others that say the same.

BAAI/bge-base-en-v1.5 on the CPU through onnxruntime; the image carries the model
(see Dockerfile). Its plain 32-bit weights, because the smaller 8-bit ones can
give different results on different processors, and the stored vectors and a
question's may come from different nodes.

A changed model or changed wording here needs a migration that empties
``evidence_vectors``: vectors of two kinds can't be compared.
"""
from __future__ import annotations

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from warn_v2.db.models import (
    VECTOR_SIZE,
    CompanyArticle,
    EvidencePassage,
    EvidenceVector,
    Notice,
)

MAX_TOKENS = 256
_BATCH = 32
_QUESTION = "Represent this sentence for searching relevant passages: "  # from its model card


class Embedder:
    """Loads the model (about 1 GB of memory), so keep one and reuse it."""

    def __init__(self, model_dir: Path | None = None, threads: int | None = None) -> None:
        # It reports its use to Microsoft otherwise, and reads this on import.
        os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
        import onnxruntime
        from tokenizers import Padding, Tokenizer, Truncation

        folder = model_dir or Path(os.environ.get("EVIDENCE_MODEL_DIR", "/models/bge-base-en-v1.5"))
        options = onnxruntime.SessionOptions()
        # By default one per core of the node, which only fight over the pod's CPU limit.
        options.intra_op_num_threads = threads or int(os.environ.get("EVIDENCE_THREADS", "1"))
        self._model = onnxruntime.InferenceSession(
            str(folder / "model.onnx"), options, providers=["CPUExecutionProvider"])
        tokenizer = Tokenizer.from_file(folder / "tokenizer.json")
        tokenizer.truncation = Truncation(MAX_TOKENS)
        tokenizer.padding = Padding()  # to the longest of the batch
        self._tokenizer = tokenizer.compile()

    def texts(self, texts: Sequence[str]) -> list[list[float]]:
        encoded = self._tokenizer.encode_batch(list(texts))
        ids = np.array([e.ids for e in encoded], dtype=np.int64)
        output: Any = self._model.run(None, {
            "input_ids": ids,
            "attention_mask": np.array([e.attention_mask for e in encoded], dtype=np.int64),
            "token_type_ids": np.zeros_like(ids),
        })[0]
        first = output[:, 0]  # this model puts the meaning in the first token
        vectors = first / np.linalg.norm(first, axis=1, keepdims=True)
        assert vectors.shape[1] == VECTOR_SIZE
        return vectors.tolist()

    def question(self, question: str) -> list[float]:
        return self.texts([_QUESTION + question])[0]


@dataclass
class Stats:
    embedded: int = 0
    left: int = 0


def embed_evidence(session: Session, embedder: Embedder, *, max_minutes: float = 60) -> Stats:
    """Give every headline and passage that has none its vector, committing each
    batch. When the time is up, the next run continues."""
    stop = time.monotonic() + max_minutes * 60
    todo = _headlines(session) + _passages(session)
    session.commit()  # don't sit in a transaction while the model works
    todo.sort(key=lambda t: len(t[1]))  # a batch is as slow as its longest text
    stats = Stats(left=len(todo))
    for start in range(0, len(todo), _BATCH):
        if time.monotonic() > stop:
            break
        batch = todo[start:start + _BATCH]
        for (source, _), vector in zip(batch, embedder.texts([t for _, t in batch]), strict=True):
            session.add(EvidenceVector(**source, embedding=vector))
        session.commit()
        stats.embedded += len(batch)
        stats.left -= len(batch)
    return stats


def _headlines(session: Session) -> list[tuple[dict[str, int], str]]:
    # The title of an SEC report is ours; its passages are what counts.
    rows = session.execute(
        select(CompanyArticle.id, CompanyArticle.title)
        .outerjoin(EvidenceVector, EvidenceVector.article_id == CompanyArticle.id)
        .where(
            EvidenceVector.id.is_(None),
            CompanyArticle.source != "sec",
            CompanyArticle.hidden_at.is_(None),
            CompanyArticle.fits.is_not(False),
        )
    )
    return [({"article_id": article_id}, title) for article_id, title in rows]


def _passages(session: Session) -> list[tuple[dict[str, int], str]]:
    """A passage rarely names the company, so its name goes in front."""
    rows = session.execute(
        select(EvidencePassage.id, EvidencePassage.text, Notice.employer, CompanyArticle.title)
        .outerjoin(EvidenceVector, EvidenceVector.passage_id == EvidencePassage.id)
        .outerjoin(Notice, Notice.notice_id == EvidencePassage.notice_id)
        .outerjoin(CompanyArticle, CompanyArticle.id == EvidencePassage.article_id)
        .where(EvidenceVector.id.is_(None), EvidencePassage.text != "")
    )
    # An SEC report's title is "ACME CORP: what it is about".
    return [({"passage_id": passage_id}, f"{employer or title.partition(':')[0]}: {text}")
            for passage_id, text, employer, title in rows]
