"""Pydantic response schemas for the WARN Index read-only API."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, model_validator


class LocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    city: str | None
    county: str | None
    state: str
    zip: str | None
    lat: Decimal | None
    lon: Decimal | None
    geocode_source: str | None


class CompanyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    # Set when this row was consolidated into another (the canonical/survivor).
    # Null on canonical rows. Just a pointer — not provider data — so safe to expose.
    canonical_company_id: int | None
    # NOTE: enrichment fields unique_id, employee_count, parent_company_name,
    # parent_unique_id, global_ultimate_name, and hq_address are deliberately NOT
    # exposed here. They are stored for internal use only; publishing provider-sourced
    # data would conflict with its redistribution terms. Surface only low-risk
    # fields (website, industry codes) publicly.
    sic_code: str | None
    sic_desc: str | None
    naics_code: str | None
    naics_desc: str | None
    website: str | None
    # True when /api/logos/{id} can serve something (admin-set logo or site
    # icon); the UI skips the request otherwise. The logo URL itself stays internal.
    has_logo: bool = False
    enriched_at: datetime | None
    enrichment_confidence: Decimal | None
    enrichment_source: str | None
    # Workers affected across non-superseded notices, rolled up over merged
    # dupes. Computed only by the companies *list* route; None elsewhere
    # ("not computed" — not zero).
    layoff_total: int | None = None


class CompanyEnrichedOut(CompanyOut):
    """CompanyOut + provider enrichment fields, minus raw unique identifiers.

    Served to paid sessions and above. Anonymous and free-tier responses use
    CompanyOut, so these keys are absent (not null) for them — the public shape
    never includes provider-sourced fields.
    """

    parent_company_name: str | None
    global_ultimate_name: str | None
    hq_address: str | None
    employee_count: int | None


class CompanyEnterpriseOut(CompanyEnrichedOut):
    """CompanyEnrichedOut + raw unique identifiers.

    Served only to enterprise/admin sessions — unique ids are the top-tier
    differentiator and never appear below this level.
    """

    unique_id: str | None
    parent_unique_id: str | None


class FamilyMemberOut(BaseModel):
    """One company in a corporate family (siblings sharing a parent_group_key).

    Anonymous by design: identifies the family only by its member WARN companies,
    never by the provider-derived parent name or the internal grouping key, per the
    selective-exposure policy on CompanyOut.
    """

    company_id: int
    name: str
    notice_count: int
    layoff_total: int
    # True for the canonical row the requested company rolls up into.
    is_self: bool


class MergedMemberOut(BaseModel):
    """A company row consolidated into another (a duplicate or store variant)."""

    company_id: int
    name: str
    notice_count: int
    layoff_total: int


class RelatedCompanyOut(BaseModel):
    """Another employer, with its filings counted inside the shared scope
    (the city for ``nearby``, the state for ``same_industry``)."""

    company_id: int
    name: str
    notice_count: int
    layoff_total: int
    last_notice: date | None


class CompanyRelatedOut(BaseModel):
    """Other employers around a company: in the city it filed for most, and in
    its industry in the same state. Each list holds the ones whose latest
    filing is closest in time to this company's, so it differs per company."""

    place: str | None  # "Newark, NJ"; None when no filing carries a city
    nearby: list[RelatedCompanyOut]
    state: str | None
    industry: str | None  # NAICS subsector or sector title; None if untrusted
    same_industry: list[RelatedCompanyOut]


class CompanyYearOut(BaseModel):
    year: int
    notice_count: int
    layoff_total: int


class CompanyStateOut(BaseModel):
    state: str
    notice_count: int
    layoff_total: int


class CompanySummaryOut(BaseModel):
    """A company's filing history at a glance (merged dupes rolled up,
    superseded notices excluded -- the same set as /companies/{id}/notices)."""

    notice_count: int
    layoff_total: int
    # Notices that published a worker count; 0 means layoff_total is "not
    # published" (count-less sources), not "no workers affected".
    counted_notices: int
    first_notice: date | None
    last_notice: date | None
    by_year: list[CompanyYearOut]
    # Sorted by workers affected, then notices.
    by_state: list[CompanyStateOut]


class NoticeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    notice_id: str
    state: str
    employer: str
    notice_date: date | None
    effective_date: date | None
    # True when effective_date is our notice-period estimate, not the source's.
    effective_date_estimated: bool
    layoff_count: int | None
    closure_type: str | None
    closure_category: str | None
    # Source free text about the notice; plain text, never HTML.
    notes: str | None
    # A supplemental filing adding workers to an earlier notice (IL).
    is_supplemental: bool
    # The source marks this filing as an update of an earlier notice (WV).
    is_amendment: bool
    # Notices that restate one layoff share event_id (the first notice's id);
    # counted_layoffs is what this notice adds to worker totals (often 0 for a
    # restatement). See warn_v2.pipeline.events.
    event_id: str | None
    counted_layoffs: int | None
    # Jobs in the notice's county in county_employment_year (BLS QCEW annual
    # average, normally the year before the notice), and layoff_count as a
    # percentage of them. Null without a matched county (or a count).
    county_employment: int | None
    county_employment_year: int | None
    county_impact_pct: float | None
    address: str | None
    source_url: str | None
    raw_notice_url: str | None
    pdf_path: str | None
    scraped_at: datetime
    company: CompanyOut | None
    location: LocationOut | None

    @model_validator(mode="after")
    def _own_event_until_grouped(self) -> NoticeOut:
        # Same rule as the exports: a notice not grouped yet is its own event.
        if self.event_id is None:
            self.event_id = self.notice_id
        return self


class ArticleOut(BaseModel):
    """A news story or press release that may explain a notice (warn_v2.news)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    title: str
    topic: str
    source: str  # 'company' | 'news' | 'sec'
    source_name: str
    published_on: date


class TimelineStepOut(BaseModel):
    """One dated thing on a timeline (warn_v2.evidence.timeline)."""

    model_config = ConfigDict(from_attributes=True)

    kind: str  # 'news' | 'company' | 'sec' | 'letter' | 'notice'
    date: date
    title: str
    url: str  # a path on this site for a notice, otherwise a full address
    text: str | None  # what the SEC report or the letter says; never a news story's text
    source_name: str | None
    topic: str | None
    article_id: int | None
    workers: int | None  # of a filing, as reported
    elsewhere: str | None  # another place that the headline names
    top: bool  # shown before "show more"
    current: bool  # the notice that the timeline is about


class EventNoticeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    notice_id: str
    notice_date: date | None
    layoff_count: int | None
    counted_layoffs: int | None
    is_amendment: bool


class NoticeEventOut(BaseModel):
    """The filings that restate one layoff (warn_v2.pipeline.events), oldest
    first. A notice that stands alone is an event of one."""

    event_id: str
    notice_count: int
    # Workers the event adds to totals: the sum of counted_layoffs.
    counted_layoffs: int
    first_notice: date | None
    last_notice: date | None
    notices: list[EventNoticeOut]


class NoticeEnrichedOut(NoticeOut):
    # Annotation override is required: Pydantic v2 serializes nested models by
    # annotation, so a CompanyEnrichedOut inside plain NoticeOut would be
    # stripped back down to CompanyOut's fields.
    company: CompanyEnrichedOut | None


class NoticeEnterpriseOut(NoticeEnrichedOut):
    company: CompanyEnterpriseOut | None


class ScraperRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    state: str
    started_at: datetime
    finished_at: datetime | None
    rows_scraped: int | None
    rows_new: int | None
    status: str
    error: str | None


class StateFreshnessOut(BaseModel):
    """Per-state stale-scraper signals (see warn_v2/observability/freshness.py).

    ``silent``: no new notice for long enough that chance is implausible
    (``p_silence`` < 0.01 at the state's prior-year rate). ``drift``: the
    state's landing page changed after it last gained a notice, >36h ago.
    """

    state: str
    newest_notice_date: date | None
    last_new_seen: datetime | None
    age_days: float | None
    baseline_n: int
    p_silence: float
    silent: bool
    source_changed_at: datetime | None
    source_final_url: str | None
    added_links: list[str]
    last_check_error: str | None
    drift: bool


class StateStatusOut(BaseModel):
    """Per-state scraper health: the latest run plus the latest *successful* run.

    Powers the public status page. One row per state that has any run history;
    states that have never run are absent (the frontend fills those in).
    """

    state: str
    last_run_at: datetime
    last_status: str
    last_finished_at: datetime | None
    rows_scraped: int | None
    rows_new: int | None
    error: str | None
    last_success_at: datetime | None
    # Notice-date coverage: how far back this state's data reaches. Null when
    # the state has runs but no (non-superseded) notices yet.
    first_notice_date: date | None
    last_notice_date: date | None
    # Where the state's archive really starts: first_notice_date, minus
    # isolated stray rows (a lone 1997 notice ahead of a series starting in
    # 2000). See runs._coverage_start. Null when there are no notices.
    coverage_start: date | None = None
    # The most recently scraped notice: newest first-seen (scraped_at) among
    # notices dated within the past year, so a backfill of older years can't
    # make a frozen scraper look fresh. Null when there is none.
    latest_notice_id: str | None = None
    latest_notice_employer: str | None = None
    latest_notice_date: date | None = None
    latest_notice_seen_at: datetime | None = None


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


class SearchCompanyOut(BaseModel):
    """Minimal company hit for the global search / autocomplete box."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class SearchNoticeOut(BaseModel):
    """Minimal notice hit for the global search / autocomplete box."""

    model_config = ConfigDict(from_attributes=True)

    notice_id: str
    employer: str
    state: str
    notice_date: date | None


class SearchResults(BaseModel):
    companies: list[SearchCompanyOut]
    notices: list[SearchNoticeOut]


class MapPinOut(BaseModel):
    """Lightweight notice projection used exclusively by the map endpoint.

    Contains only the 7 fields the map popup actually renders, keeping the
    response ~7x smaller than a full NoticeOut so all geocoded notices can
    be returned in a single fetch without hitting payload size concerns.
    """

    model_config = ConfigDict(from_attributes=True)

    notice_id: str
    employer: str
    state: str
    notice_date: date | None
    layoff_count: int | None
    lat: float
    lon: float
