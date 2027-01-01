"""The part of the last run that CI plays back, and the notices it needs.

tests/test_ask_bench.py has these recorded answers made again: the same lookups, then
the same text. So it notices when a tool stops giving the number or the link behind
an answer that was right.

    python -m benchmarks.ask.recorded     # writes NOTICES again, after changing PARTS
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from benchmarks.ask.run import CACHE
from benchmarks.query_tools import snapshot
from benchmarks.query_tools.questions import Y, sel

NOTICES = Path(__file__).with_name("recorded.parquet")
# Each question, and the part of the public dataset that it is about.
PARTS = {
    "or-q1": {"state": "OR", **Y[2024]},
    "md-2026": {"state": "MD", **Y[2026]},
    "co-closures": {"state": "CO", **Y[2024]},
    "largest-wi": {"state": "WI", **Y[2025]},
    "deere-2024": {"state": "IA", **Y[2024]},
    "records-vt": {"state": "VT"},
    "link": {"state": "UT", **Y[2024]},
    "no-source": {"state": "SC", **Y[2023]},
}

if __name__ == "__main__":
    df = snapshot.load(CACHE)
    pd.concat([sel(df, **part) for part in PARTS.values()]).to_parquet(NOTICES, index=False)
