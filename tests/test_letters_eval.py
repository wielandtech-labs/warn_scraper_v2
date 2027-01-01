"""The published letter evaluation, replayed from recordings (no key, GPU or letter).

The recordings are raw model answers, so a change to the checks in
warn_v2.letters.facts is measured here. When a change is meant, record again or
update the report (docs/ml/letter-facts.md says how).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from warn_v2.letters import facts
from warn_v2.letters.evaluate import FILLED, PUBLISHED, load, score, tables

# Least precision on the held-out letters of what the backfill writes.
FLOORS = {"worker_count": 0.85, FILLED: 0.9, "first_separation": 0.95, PUBLISHED: 0.9}
ROOT = Path(__file__).resolve().parent.parent
RECORDED = ROOT / "tests" / "fixtures" / "letters"
REPORT = ROOT / "docs" / "ml" / "letter-facts.md"
MODEL = "qwen3-14b"  # what production reads letters with


@pytest.mark.parametrize("split", ["test", "dev"])
def test_the_report_shows_what_the_code_does(split):
    assert tables(RECORDED, split) in REPORT.read_text(), (
        "run: python -m warn_v2.letters.evaluate tests/fixtures/letters")


def test_the_recordings_belong_to_this_prompt():
    assert json.loads((RECORDED / "version.json").read_text()) == facts.VERSION


def test_what_is_written_to_notices_is_precise_enough():
    s = score(load(RECORDED / "labels.jsonl"), load(RECORDED / f"{MODEL}.jsonl"), "test")
    for field, least in FLOORS.items():
        assert s[field].precision >= least, field


def test_no_contact_details_are_published():
    for path in RECORDED.glob("*.jsonl"):
        for line in path.read_text().splitlines():
            row = json.loads(line)
            row.pop("id")
            assert not facts.has_contact(json.dumps(row, ensure_ascii=False)), path.name
