"""The fixed data: one pinned revision of our public dataset, as a database."""
from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, time
from pathlib import Path

import httpx
import pandas as pd
from sqlalchemy import create_engine, insert
from sqlalchemy.engine import Engine

from warn_v2.db.models import Base, Company, Location, Notice, ScraperRun

REPO = "warn-index/us-warn-layoffs"
REVISION = "36ac27a41a4f1a254f302d339dbe3f45a763dd6e"
SHA256 = "2806e54bd1cec18e78535961706756226974b30f3810293852241512f5102c20"
TAKEN = date(2026, 12, 28)
URL = f"https://huggingface.co/datasets/{REPO}/resolve/{REVISION}/warn_dataset.parquet"


def load(cache: Path) -> pd.DataFrame:
    path = cache / f"{REVISION[:12]}.parquet"
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        resp = httpx.get(URL, follow_redirects=True, timeout=120)
        resp.raise_for_status()
        path.write_bytes(resp.content)
    if hashlib.sha256(path.read_bytes()).hexdigest() != SHA256:
        raise SystemExit(f"{path} is not the pinned snapshot; delete it and try again")
    return pd.read_parquet(path)


def _records(df: pd.DataFrame) -> list[dict]:
    return df.astype(object).where(df.notna(), None).to_dict("records")


def build(df: pd.DataFrame, url: str) -> Engine:
    """Load the snapshot into an empty database.

    The public file has no company ids, and leaves out industry codes that are
    not confirmed, so a company here is a distinct company_name."""
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    codes = df.groupby("company_name")[["naics_code", "naics_desc"]].first()
    company_ids = {name: i for i, name in enumerate(codes.index, start=1)}
    companies = codes.reset_index(names="name")
    companies["id"] = companies["name"].map(company_ids)

    place = ["state", "city", "county"]
    places = df[place].drop_duplicates().dropna(subset=["city", "county"], how="all")
    places = places.assign(id=range(1, len(places) + 1))

    columns = [
        "notice_id", "state", "employer", "notice_date", "effective_date",
        "effective_date_estimated", "layoff_count", "counted_layoffs", "closure_category",
        "is_supplemental", "is_amendment", "notes", "event_id", "source_url", "raw_notice_url",
    ]
    notices = df[columns].assign(company_id=df["company_name"].map(company_ids))
    notices["location_id"] = df[place].merge(places, on=place, how="left")["id"].to_numpy()
    taken = datetime.combine(TAKEN, time(12), UTC)
    notices["scraped_at"] = taken

    with engine.begin() as conn:
        conn.execute(insert(Company), _records(companies))
        conn.execute(insert(Location), _records(places))
        conn.execute(insert(Notice), _records(notices))
        conn.execute(insert(ScraperRun), [
            {"state": s, "status": "ok", "started_at": taken, "finished_at": taken}
            for s in sorted(df["state"].unique())
        ])
    return engine
