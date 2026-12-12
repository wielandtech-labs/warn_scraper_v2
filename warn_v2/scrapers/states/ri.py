"""Rhode Island WARN scraper.

Source: https://dlt.ri.gov/employers/worker-adjustment-and-retraining-notification-warn
Data:   an xlsx linked from the page above, discovered each run. The upload
        path and name change on re-publish (seen: files/2025-06/Warn%20Report.xlsx
        -> files/2026-10/Warn%20Report%20%281%29.xlsx, while the old URL kept
        serving a stale copy with 200), so the newest files/YYYY-MM/ link wins.

Schema (Excel, all-years workbook with sheets: 2026, 2025, 2024, Previous Years):
  WARN Date | Date Received | Company Name | Location of Layoffs |
  Number Affected | Effective Date | Closing Yes/No | Union Yes/No | Union Address

Each sheet starts with a title row, two blank rows, then the header row, then data.
"Closing Yes/No" maps Yes to closure_type "Closure" and No to "Layoff"; the
cell can carry a note ("Yes - HQ Relocating"), so only the leading word counts.
"Number Affected" can be an integer (native) or a messy string like
"9,891 Remote Workers (2 from RI)"; we extract the first integer found.

The workbook RI uploaded on 2026-06-29 is truncated mid-central-directory (no
end-of-central-directory record), which zipfile rejects outright even though
every member's local entry + data is intact. ``_rebuild_zip`` recovers such
files by walking the local file headers and re-archiving the members.
"""
from __future__ import annotations

import io
import re
import struct
import zipfile
import zlib
from urllib.parse import unquote, urljoin, urlparse

import httpx
import openpyxl
from bs4 import BeautifulSoup

from warn_v2.scrapers._helpers import as_date, as_str
from warn_v2.scrapers.base import NoticeRow, ParseFailed, ScrapeFailed
from warn_v2.scrapers.http_cache import conditional_get
from warn_v2.scrapers.registry import register

PAGE_URL = (
    "https://dlt.ri.gov/employers/worker-adjustment-and-retraining-notification-warn"
)
SOURCE_URL = PAGE_URL

_UA = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) warn-v2/0.1"
    )
}

_LEADING_INT = re.compile(r"\d[\d,]*")

_DATA_SHEETS = ("2026", "2025", "2024", "Previous Years")

# Filename "Warn Report.xlsx", or a re-upload "Warn Report (1).xlsx".
_XLSX_NAME_RE = re.compile(r"^warn[ _-]*report(?: \((\d+)\))?\.xlsx$", re.IGNORECASE)
_FILE_MONTH_RE = re.compile(r"/files/(\d{4})-(\d{2})/")


def _pick_xlsx_url(html: bytes | str) -> str:
    """Return the newest WARN xlsx link on the landing page (by files/YYYY-MM/)."""
    soup = BeautifulSoup(html, "lxml")
    # Key: (upload year, upload month, re-upload number) -- a same-month
    # re-upload "Warn Report (1).xlsx" beats "Warn Report.xlsx".
    candidates: list[tuple[tuple[int, int, int], str]] = []
    for a in soup.find_all("a", href=True):
        url = urljoin(PAGE_URL, a["href"])
        path = urlparse(url).path
        name = _XLSX_NAME_RE.match(unquote(path.rsplit("/", 1)[-1]))
        if name is None:
            continue
        m = _FILE_MONTH_RE.search(path)
        ym = (int(m[1]), int(m[2])) if m else (0, 0)
        candidates.append(((*ym, int(name[1] or 0)), url))
    if not candidates:
        raise ScrapeFailed("RI: could not find WARN xlsx link on landing page")
    return max(candidates)[1]


def _discover_url() -> str:
    try:
        r = httpx.get(PAGE_URL, headers=_UA, timeout=30, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise ScrapeFailed(f"RI: page fetch error: {e}") from e
    return _pick_xlsx_url(r.content)


class RIScraper:
    state = "RI"
    source_url = SOURCE_URL
    expected_row_range = (5, 5_000)
    required_fields = frozenset({"employer", "notice_date"})

    def fetch(self) -> bytes:
        xl_url = _discover_url()
        try:
            return conditional_get(xl_url, state=self.state, headers=_UA, timeout=60)
        except httpx.HTTPError as e:
            raise ScrapeFailed(f"GET {xl_url}: {e}") from e

    def parse(self, raw: bytes) -> list[NoticeRow]:
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw))
        except Exception as first_err:
            try:
                wb = openpyxl.load_workbook(io.BytesIO(_rebuild_zip(raw)))
            except Exception:
                raise ParseFailed(
                    f"RI XLSX: could not open workbook: {first_err}"
                ) from first_err

        rows: list[NoticeRow] = []
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows.extend(_parse_sheet(ws))

        if not rows:
            raise ParseFailed("RI XLSX: no data rows found in any sheet")
        return rows


def _parse_sheet(ws) -> list[NoticeRow]:
    all_rows = list(ws.iter_rows(values_only=True))
    # Find the header row: first row where first cell matches "warn date"
    header_idx: int | None = None
    for i, row in enumerate(all_rows):
        first = str(row[0]).strip().lower() if row[0] is not None else ""
        if "warn date" in first or first == "warn date":
            header_idx = i
            break
    if header_idx is None:
        return []

    header = [
        str(h).strip().lower().rstrip(" *").rstrip() if h is not None else ""
        for h in all_rows[header_idx]
    ]
    # Normalize trailing-space column names like "company name "
    header = [h.rstrip() for h in header]

    col: dict[str, int] = {name: i for i, name in enumerate(header) if name}

    # Find Company Name col (may have asterisk/note suffix in older sheets)
    company_col = next(
        (col[k] for k in col if k.startswith("company name")), col.get("company name")
    )
    if company_col is None:
        return []

    warn_date_col = col.get("warn date")
    if warn_date_col is None:
        return []

    rows: list[NoticeRow] = []
    for raw_row in all_rows[header_idx + 1 :]:
        employer = as_str(raw_row[company_col])
        if not employer:
            continue
        notice_date = as_date(raw_row[warn_date_col])
        if notice_date is None:
            continue

        eff_col = col.get("effective date")
        loc_col = col.get("location of layoffs")
        num_col = col.get("number affected")
        closing_col = col.get("closing yes/no")

        location_raw = as_str(raw_row[loc_col]) if loc_col is not None else None
        city = as_str(location_raw.split(",")[0].strip()) if location_raw else None

        count_raw = raw_row[num_col] if num_col is not None else None
        layoff_count = _parse_count(count_raw)

        closing_val = (
            str(raw_row[closing_col]).strip().lower() if closing_col is not None else ""
        )
        # A WARN notice that is not a closing is a layoff (same rule as CT).
        # Only the leading word counts: "Yes - HQ Relocating" is a closing.
        closing_word = re.match(r"[a-z]*", closing_val)[0]
        closure_type = {"yes": "Closure", "no": "Layoff"}.get(closing_word)

        rows.append(
            NoticeRow(
                state="RI",
                employer=employer,
                notice_date=notice_date,
                effective_date=(
                    as_date(raw_row[eff_col]) if eff_col is not None else None
                ),
                layoff_count=layoff_count,
                closure_type=closure_type,
                city=city,
                source_url=SOURCE_URL,
            )
        )
    return rows


def _rebuild_zip(data: bytes) -> bytes:
    """Re-archive a zip whose central directory is truncated/missing.

    Walks the sequential local file headers (``PK\\x03\\x04``), decompresses
    each member, and writes them into a fresh in-memory archive. Only handles
    entries whose sizes are in the local header (no data-descriptor flag) —
    which is how Excel writes xlsx. Raises on anything unrecoverable.
    """
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        pos = 0
        while True:
            i = data.find(b"PK\x03\x04", pos)
            if i < 0 or len(data) < i + 30:
                break
            _, _, flags, method, _, _, _, csize, _, nlen, elen = struct.unpack(
                "<IHHHHHIIIHH", data[i : i + 30]
            )
            if flags & 0x0008:  # sizes deferred to a data descriptor — can't walk
                raise ValueError("zip member uses a data descriptor")
            name = data[i + 30 : i + 30 + nlen].decode("utf-8", "replace")
            start = i + 30 + nlen + elen
            comp = data[start : start + csize]
            if len(comp) < csize:  # member itself truncated — stop at what we have
                break
            zout.writestr(name, zlib.decompress(comp, -15) if method == 8 else comp)
            pos = start + csize
    return out.getvalue()


def _parse_count(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if not _is_nan(value) else None
    s = str(value)
    m = _LEADING_INT.search(s)
    if m:
        return int(m.group().replace(",", ""))
    return None


def _is_nan(v: float) -> bool:
    return v != v  # standard NaN check


register(RIScraper())
