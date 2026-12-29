"""A story found for a company."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Article:
    url: str
    title: str
    source_name: str
    source: str  # 'news' | 'company' | 'sec'
    published_on: date
    topic: str | None = None  # known from the source; else read from the title
