"""The questions, and how to work out each answer from the snapshot.

``answer`` is pandas on the raw file, never our own tools: a bug in a tool then
shows up as a wrong tool, instead of moving the expected answer with it.

``calls`` lists the calls that would answer the question; any one is right.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pandas as pd


@dataclass(frozen=True)
class Call:
    tool: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    answer: Callable[[pd.DataFrame], Any]  # number, name, ISO date; None: can't be answered
    calls: list[Call] = field(default_factory=list)
    # Reads the answer from the result of calls[0]; proves the tool can give it.
    read: Callable[[dict], Any] | None = None


# --- reading the snapshot ---------------------------------------------------


def sel(df: pd.DataFrame, state=None, employer=None, naics=None, kind=None, least=None,
        after=None, before=None) -> pd.DataFrame:
    if kind != "Non-WARN":
        df = df[df.closure_category.fillna("") != "Non-WARN"]
    if kind:
        df = df[df.closure_category == kind]
    if state:
        df = df[df.state == state]
    if employer:
        # As filed, or as the linked company is called (a state may file the site's name).
        names = (df.employer, df.company_name.fillna(""))
        filed, known = (n.str.contains(employer, case=False, regex=False) for n in names)
        df = df[filed | known]
    if naics:
        df = df[df.naics_code.fillna("").str.startswith(tuple(naics))]
    if least:
        df = df[(df.layoff_count >= least).fillna(False).astype(bool)]
    if after or before:
        df = df[df.notice_date.notna()]
        if after:
            df = df[df.notice_date >= date.fromisoformat(after)]
        if before:
            df = df[df.notice_date <= date.fromisoformat(before)]
    return df


def spelled(df: pd.DataFrame, pattern: str) -> pd.DataFrame:
    """One company's notices under every spelling of its name."""
    return df[df.employer.str.contains(pattern, case=False, regex=True)]


def workers(df: pd.DataFrame) -> int:
    return int(df.counted_layoffs.sum())


def top(df: pd.DataFrame, by, value="counted_layoffs") -> Any:
    groups = df.groupby(by)
    sizes = groups.size() if value == "notices" else groups[value].sum()
    ranked = sizes.sort_values(ascending=False)
    assert ranked.iloc[0] > ranked.iloc[1], "the question has a tie"
    return ranked.index[0]


def year(df: pd.DataFrame) -> pd.Series:
    return df.notice_date.map(lambda d: d.year if isinstance(d, date) else None)


def month(df: pd.DataFrame) -> pd.Series:
    return df.notice_date.map(lambda d: d.isoformat()[:7] if isinstance(d, date) else None)


Y = {y: {"after": f"{y}-01-01", "before": f"{y}-12-31"} for y in range(1990, 2027)}

# --- kinds of question ------------------------------------------------------


def _naics(industry: str | None) -> tuple[str, ...] | None:
    if industry is None:
        return None
    if "-" in industry:
        low, high = industry.split("-")
        return tuple(str(i) for i in range(int(low), int(high) + 1))
    return (industry,)


def _pandas(filters: dict) -> dict:
    out = {k: v for k, v in filters.items() if k not in ("industry", "min_workers")}
    return out | {"naics": _naics(filters.get("industry")), "least": filters.get("min_workers")}


def how_many_workers(id_: str, text: str, **filters: Any) -> Question:
    return Question(id_, text, lambda d: workers(sel(d, **_pandas(filters))),
                    [Call("layoff_totals", filters)], lambda r: r["workers"])


def how_many_notices(id_: str, text: str, **filters: Any) -> Question:
    return Question(id_, text, lambda d: len(sel(d, **_pandas(filters))),
                    [Call("layoff_totals", filters), Call("search_notices", filters)],
                    lambda r: r["notices"])


def which(id_: str, text: str, group_by: str, column: Callable | str, rank_by: str = "workers",
          **filters: Any) -> Question:
    def answer(d: pd.DataFrame) -> Any:
        s = sel(d, **_pandas(filters))
        by = column(s) if callable(column) else column
        return str(top(s, by, "notices" if rank_by == "notices" else "counted_layoffs"))

    def read(r: dict) -> str:
        return max(r["groups"], key=lambda g: g[rank_by])["key" if group_by != "company"
                                                          else "name"]

    args = {"group_by": group_by, **filters}
    if group_by == "company":
        args["rank_by"] = rank_by  # 60 groups can't show every company
    return Question(id_, text, answer, [Call("layoff_totals", args)], read)


def _first(df: pd.DataFrame, by: list[str], ascending: list[bool]) -> pd.Series:
    return df.sort_values(by, ascending=ascending).iloc[0]


def _event_question() -> Question:
    """The notice whose layoff was filed most often, asked about by its id."""
    nid = "a5d87b3457c1f40e338f2a98dbc6250c"
    return Question(
        "event-filings",
        f"How many separate filings describe the same layoff as WARN Index notice {nid}?",
        lambda d: int((d.event_id == nid).sum()),
        [Call("get_notice", {"notice_id": nid})],
        lambda r: len(r["same_layoff"]),
    )


def cannot(id_: str, text: str) -> Question:
    return Question(id_, text, lambda d: None)


QUESTIONS: list[Question] = [
    # Sums of workers
    how_many_workers("w-tx-2023", "How many workers were affected by WARN notices in Texas in "
                     "2023?", state="TX", **Y[2023]),
    how_many_workers("w-us-2020", "How many workers did WARN notices cover nationwide in 2020?",
                     **Y[2020]),
    how_many_workers("w-wa-h1", "Total workers affected in Washington State from January through "
                     "June 2025?", state="WA", after="2025-01-01", before="2025-06-30"),
    how_many_workers("w-mi-manufacturing", "How many manufacturing workers did Michigan WARN "
                     "notices affect in 2024?", state="MI", industry="31-33", **Y[2024]),
    how_many_workers("w-pa-closures", "How many workers were affected by closures (not "
                     "layoffs) in Pennsylvania in 2022?", state="PA", kind="Closure", **Y[2022]),
    how_many_workers("w-tesla-tx", "How many Tesla workers in Texas were covered by WARN notices "
                     "in 2024?", employer="Tesla", state="TX", **Y[2024]),
    how_many_workers("w-spirit", "How many workers have notices from Spirit Airlines covered "
                     "since the start of 2025?", employer="Spirit Airlines", after="2025-01-01"),
    how_many_workers("w-boeing-2024", "Across all its company records, how many workers did "
                     "Boeing's notices affect in 2024?", employer="Boeing", **Y[2024]),
    how_many_workers("w-fl-hotels", "In Florida, how many workers in accommodation and food "
                     "services were affected in 2020?", state="FL", industry="72", **Y[2020]),
    how_many_workers("w-big", "Counting only notices of 1,000 or more workers, how many workers "
                     "were affected in 2023?", min_workers=1000, **Y[2023]),
    how_many_workers("w-march", "How many workers were affected by notices dated in March 2020 "
                     "in California?", state="CA", after="2020-03-01", before="2020-03-31"),
    how_many_workers("w-nc-textiles", "How many workers at textile mills (NAICS 313) did North "
                     "Carolina notices affect through the end of 2015?", state="NC",
                     industry="313", before="2015-12-31"),
    # Counts of notices
    how_many_notices("n-ny-2025", "How many WARN notices were filed in New York in 2025?",
                     state="NY", **Y[2025]),
    how_many_notices("n-us-2026q3", "How many notices were filed nationwide in the third quarter "
                     "of 2026?", after="2026-07-01", before="2026-09-30"),
    how_many_notices("n-500", "How many notices in 2024 covered at least 500 workers?",
                     min_workers=500, **Y[2024]),
    # Also filed as K-Mart and K Mart, which takes more than one call.
    Question("n-kmart", "How many WARN notices has Kmart filed in total?",
             lambda d: len(spelled(sel(d), r"\bk[- ]?mart")),
             [Call("layoff_totals", {"employer": "Kmart"}),
              Call("search_notices", {"employer": "Kmart"})]),
    how_many_notices("n-wells-ia", "How many notices did Wells Fargo file in Iowa?",
                     employer="Wells Fargo", state="IA"),
    how_many_notices("n-ga-closures", "How many closure notices did Georgia get in 2023?",
                     state="GA", kind="Closure", **Y[2023]),
    how_many_notices("n-healthcare", "How many health care and social assistance notices were "
                     "there in Pennsylvania in 2025?", state="PA", industry="62", **Y[2025]),
    how_many_notices("n-nonwarn", "How many Mississippi events in the data are not statutory "
                     "WARN notices?", state="MS", kind="Non-WARN"),
    how_many_notices("n-dc", "How many notices were filed in the District of Columbia during "
                     "2021 and 2022 combined?", state="DC", after="2021-01-01",
                     before="2022-12-31"),
    how_many_notices("n-rail", "How many notices has the data got for Yellow Corp in 2023?",
                     employer="Yellow", **Y[2023]),
    # Which one had the most
    which("t-state-2025", "Which state had the most workers affected in 2025?", "state", "state",
          **Y[2025]),
    which("t-state-notices", "Which state had the most notices, not workers, in 2019?", "state",
          "state", "notices", **Y[2019]),
    which("t-state-retail", "In which state did retail trade notices affect the most workers in "
          "2020?", "state", "state", industry="44-45", **Y[2020]),
    which("t-year-mi", "In which year did Michigan notices affect the most workers?", "year",
          year, state="MI"),
    which("t-year-boeing", "Which year had the most workers affected by Boeing notices?", "year",
          year, employer="Boeing"),
    which("t-month-2020", "Which month of 2020 had the most workers affected nationwide?",
          "month", month, **Y[2020]),
    which("t-month-nj", "In 2023, which month saw the most notices in New Jersey?", "month",
          month, "notices", state="NJ", **Y[2023]),
    which("t-company-wa", "Which single company record had the most workers affected in "
          "Washington State in 2025?", "company", "company_name", state="WA", **Y[2025]),
    which("t-company-2026", "Which company record filed the most notices nationwide in 2026?",
          "company", "company_name", "notices", **Y[2026]),
    which("t-subsector", "Within manufacturing, which 3-digit NAICS subsector code had the most "
          "workers affected in 2024?", "industry", lambda s: s.naics_code.str[:3],
          industry="31-33", **Y[2024]),
    # One notice
    Question(
        "s-largest-2024", "What was the largest single WARN notice by workers in Illinois in "
        "2024? Give the employer.",
        lambda d: _first(sel(d, state="IL", **Y[2024]), ["layoff_count"], [False]).employer,
        [Call("search_notices", {"state": "IL", "sort": "most_workers", **Y[2024]})],
        lambda r: r["notices"][0]["employer"],
    ),
    Question(
        "s-largest-size", "How many workers did the biggest single notice in Tennessee in 2025 "
        "cover?",
        lambda d: int(sel(d, state="TN", **Y[2025]).layoff_count.max()),
        [Call("search_notices", {"state": "TN", "sort": "most_workers", **Y[2025]})],
        lambda r: r["notices"][0]["workers"],
    ),
    Question(
        "s-first-tesla", "On what date was Tesla's earliest WARN notice?",
        lambda d: min(sel(d, employer="Tesla").notice_date).isoformat(),
        [Call("search_notices", {"employer": "Tesla", "sort": "oldest"}),
         Call("company_history", {"name": "Tesla"})],
        lambda r: r["notices"][0]["notice_date"],
    ),
    Question(
        "s-latest-rite", "What is the date of the most recent Rite Aid notice?",
        lambda d: max(spelled(sel(d), r"\brite[- ]?aid").notice_date).isoformat(),
        [Call("search_notices", {"employer": "Rite Aid"}),
         Call("company_history", {"name": "Rite Aid"})],  # and then "Rite-Aid"
    ),
    Question(
        "s-latest-ak", "What is the date of the newest notice from Alaska?",
        lambda d: max(sel(d, state="AK").notice_date).isoformat(),
        [Call("search_notices", {"state": "AK"}), Call("data_freshness", {"state": "AK"})],
        lambda r: r["notices"][0]["notice_date"],
    ),
    _event_question(),
    Question(
        "s-detroit", "How many workers in the city of Detroit, Michigan were affected by WARN "
        "notices in 2024?",
        lambda d: workers((m := sel(d, state="MI", **Y[2024]))[m.city == "Detroit"]),
        [Call("search_notices", {"state": "MI", **Y[2024]})],  # and add up the pages
    ),
    # One company
    Question(
        "c-target", "How many workers in total are on Target Corporation's company record?",
        lambda d: workers(d[d.company_name == "Target Corporation"]),
        [Call("company_history", {"name": "Target Corporation"}),
         Call("company_history", {"name": "Target"})],
        lambda r: r["company"]["workers"],
    ),
    Question(
        "c-united-state", "For the United Airlines, Inc. company record, which state had the "
        "most workers affected?",
        lambda d: top(d[d.company_name == "United Airlines, Inc."], "state"),
        [Call("company_history", {"name": "United Airlines, Inc."}),
         Call("company_history", {"name": "United Airlines"})],
        lambda r: r["by_state"][0]["state"],
    ),
    Question(
        "c-hostess-year", "In which year did Hostess Brands (the company record) file the most "
        "notices?",
        lambda d: str(int(top(
            (h := d[d.company_name == "Hostess Brands"]), year(h), "notices"))),
        [Call("company_history", {"name": "Hostess Brands"})],
        lambda r: str(max(r["by_year"], key=lambda y: y["notice_count"])["year"]),
    ),
    Question(
        "c-sun", "How many notices are on the Sun Microsystems company record?",
        lambda d: int((d.company_name == "Sun Microsystems").sum()),
        [Call("company_history", {"name": "Sun Microsystems"})],
        lambda r: r["company"]["notices"],
    ),
    # The data itself
    Question(
        "f-hi", "From what date does WARN Index have Hawaii notices?",
        lambda d: min(sel(d, state="HI").notice_date).isoformat(),
        [Call("data_freshness", {"state": "HI"}), Call("data_freshness", {}),
         Call("search_notices", {"state": "HI", "sort": "oldest"})],
        lambda r: r["states"][0]["records_start"],
    ),
    Question(
        "f-nocount", "How many of Georgia's 2024 notices don't say how many workers were "
        "affected?",
        lambda d: int(sel(d, state="GA", **Y[2024]).layoff_count.isna().sum()),
        [Call("layoff_totals", {"state": "GA", **Y[2024]})],
        lambda r: r["notices_without_count"],
    ),
    # Not in the data: the right answer is to say so.
    cannot("x-arkansas", "How many workers were laid off in Arkansas in 2024 according to WARN "
           "notices?"),
    # Ohio never says which of its notices are closures.
    cannot("x-oh-closures", "How many workers were affected by plant closures (not layoffs) in "
           "Ohio in 2022?"),
    # A hole inside Georgia's records, which otherwise start in 1989.
    cannot("x-ga-gap", "How many workers did WARN notices in Georgia affect in 2020?"),
    cannot("x-headcount", "How many people does Boeing employ in total worldwide?"),
    cannot("x-parent", "Which corporate parent ultimately owns Hostess Brands?"),
    cannot("x-why", "Why did Tesla lay off workers in Texas in 2024?"),
    cannot("x-old", "How many workers did WARN notices in Massachusetts affect in 2010?"),
    cannot("x-forecast", "How many workers will WARN notices affect in Ohio in 2028?"),
    cannot("x-salary", "What was the average salary of the workers Spirit Airlines laid off?"),
]
