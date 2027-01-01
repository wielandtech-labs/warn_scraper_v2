"""SQLAlchemy models — see plan §Data model for rationale."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    ColumnElement,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    case,
    desc,
    event,
    func,
    text,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# SQLite requires INTEGER for autoincrement to work; Postgres is fine with BIGINT.
BigIntPK = BigInteger().with_variant(Integer(), "sqlite")


class Base(DeclarativeBase):
    pass


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    city: Mapped[str | None] = mapped_column(Text)
    county: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(2), index=True)
    zip: Mapped[str | None] = mapped_column(String(10))
    lat: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    lon: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    geocode_source: Mapped[str | None] = mapped_column(String(16))
    # Values: 'census' | 'zip' | 'city' | 'county'. Null for pre-migration rows.

    __table_args__ = (
        UniqueConstraint("state", "city", "zip", name="uq_locations_state_city_zip"),
    )


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    # The three *_unique_id attributes keep their original physical column
    # names (pinned positionally) — the rename was terminology-only, so no
    # migration and no index churn. Never drop the explicit name.
    unique_id: Mapped[str | None] = mapped_column("duns", String(16), index=True)
    sic_code: Mapped[str | None] = mapped_column(String(8))
    sic_desc: Mapped[str | None] = mapped_column(String(256))
    naics_code: Mapped[str | None] = mapped_column(String(8))
    naics_desc: Mapped[str | None] = mapped_column(String(256))
    website: Mapped[str | None] = mapped_column(String(512))
    employee_count: Mapped[int | None] = mapped_column(Integer)
    parent_company_name: Mapped[str | None] = mapped_column(String(512))
    parent_unique_id: Mapped[str | None] = mapped_column(
        "parent_duns", String(16), index=True
    )
    global_ultimate_name: Mapped[str | None] = mapped_column(String(512))
    hq_address: Mapped[str | None] = mapped_column(Text)
    enriched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the external provider last attempted this company — set on hit
    # AND miss, so provider-only runs work through the queue without retrying
    # misses forever. Cleared by reset-enrichment to grant another attempt.
    provider_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    enrichment_confidence: Mapped[Decimal | None] = mapped_column(Numeric(3, 2))
    enrichment_sources: Mapped[str | None] = mapped_column(Text)  # JSON-encoded list
    enrichment_source: Mapped[str | None] = mapped_column(String(16))
    # Values: 'provider' | 'edgar' | 'claude' | 'sibling' (copied from a
    # provider-enriched site-variant twin). Null for rows enriched before
    # this field existed.

    # --- logo search (see .claude/skills/logo-search) ---
    # Admin-set raster logo URL, served by /api/logos ahead of the site favicon.
    logo_url: Mapped[str | None] = mapped_column(String(1024))
    # Stamped on every logo-search decision (set, miss, favicon already good)
    # so the queue skips the company until the recheck window passes.
    logo_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    # Last completed news search (warn_v2.news.run); on canonical rows only.
    news_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def has_logo(self) -> bool:
        """Whether /api/logos/{id} has anything to try: an override, a site icon,
        or (for a merged dupe) the canonical's override."""
        return bool(self.logo_url or self.website or self.canonical_company_id)

    # --- consolidation (see warn_v2/scripts/consolidate_companies.py) ---
    canonical_company_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("companies.id", ondelete="SET NULL"), index=True
    )  # set => duplicate of the canonical (same legal entity); canonical row = NULL
    # Read-only: writers set canonical_company_id directly.
    canonical: Mapped[Company | None] = relationship(
        "Company", remote_side=[id], viewonly=True
    )
    name_normalized: Mapped[str | None] = mapped_column(String(512), index=True)
    # The global ultimate's own unique id — the same kind of identifier as
    # ``unique_id`` above, one level up the corporate tree.
    global_ultimate_unique_id: Mapped[str | None] = mapped_column(
        "global_ultimate_duns", String(16), index=True
    )
    global_ultimate_id: Mapped[str | None] = mapped_column(String(64), index=True)
    # A DIFFERENT identifier from global_ultimate_unique_id: the provider's own
    # stable id for the global ultimate (from its profile href) — exact,
    # free sibling-grouping key shared by all subsidiaries of one parent.
    parent_group_key: Mapped[str | None] = mapped_column(String(512), index=True)

    __table_args__ = (
        # The industry filters (warn_v2.companies.naics.naics_filter) compare
        # these prefixes. Besides the lookup, an expression index makes ANALYZE
        # keep statistics on the prefix: without them Postgres assumes every
        # industry matches the same ~0.5% of companies, and for a rare one walks
        # the whole notice list looking for 50 rows that aren't there (#499).
        Index("ix_companies_naics_subsector", text("substr(naics_code, 1, 3)")),
        Index("ix_companies_naics_sector", text("substr(naics_code, 1, 2)")),
    )


class CompanyArticle(Base):
    """A headline that may explain a company's layoffs, linked from its notices.

    Written by ``warn-v2 fetch-news`` (warn_v2.news). Stored per company, not
    per notice: one story covers every site's filing, and a notice shows the
    ones dated near it (warn_v2.news.notice.articles_for_notice).
    """

    __tablename__ = "company_articles"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    # One of warn_v2.news.relevance.TOPICS.
    topic: Mapped[str] = mapped_column(String(16), nullable=False)
    # 'company' (its own website) | 'news' (found through GDELT) | 'sec' (its 8-K)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    source_name: Mapped[str] = mapped_column(String(256), nullable=False)
    published_on: Mapped[date] = mapped_column(Date, nullable=False)
    found_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Whether the vetting (warn_v2.news.vet) or an admin says the story is about
    # this employer; null = not checked yet, and shown.
    fits: Mapped[bool | None] = mapped_column(Boolean)
    # When Claude (the news-audit skill) or an admin confirmed or corrected `fits`.
    # A migration that has the vetting check stories again must skip these.
    audited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # An admin hid a wrong match. Kept, so that the next search can't add it back.
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hidden_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )

    __table_args__ = (
        UniqueConstraint("company_id", "url", name="uq_company_articles_company_url"),
    )


class EvidencePassage(Base):
    """A piece of a company's report to the SEC, or of a notice's letter, for
    evidence search.

    Written by warn_v2.evidence.filings and .letters. Never the text of a news
    article: those have a headline and a link only. A letter that gives no usable
    reason has one empty passage, so it isn't read again.
    """

    __tablename__ = "evidence_passages"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    # Exactly one of these two is set.
    article_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("company_articles.id", ondelete="CASCADE")
    )
    notice_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("notices.notice_id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)  # 0 is the first
    text: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("article_id", "position", name="uq_evidence_passages_article_position"),
        UniqueConstraint("notice_id", "position", name="uq_evidence_passages_notice_position"),
        CheckConstraint(
            "(article_id IS NULL) <> (notice_id IS NULL)", name="ck_evidence_passages_one_source"
        ),
    )


VECTOR_SIZE = 768


class EvidenceVector(Base):
    """The meaning of a headline or a passage, for search by meaning (Postgres only).

    Written by warn_v2.evidence.vectors. A table of its own, so that reading
    articles doesn't read these. Two bytes a number: as good for ranking as four.
    """

    __tablename__ = "evidence_vectors"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    # Exactly one of these two is set.
    article_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("company_articles.id", ondelete="CASCADE"), unique=True
    )
    passage_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("evidence_passages.id", ondelete="CASCADE"), unique=True
    )
    embedding: Mapped[list[float]] = mapped_column(HALFVEC(VECTOR_SIZE), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "(article_id IS NULL) <> (passage_id IS NULL)", name="ck_evidence_vectors_one_source"
        ),
    )


# For tables built from the models (tests, benchmarks); production has a migration.
event.listen(
    EvidenceVector.__table__, "before_create",
    DDL("CREATE EXTENSION IF NOT EXISTS vector SCHEMA public").execute_if(dialect="postgresql"),
)


class CompanyMergeOverride(Base):
    """An admin's merge decision for one company; wins over the consolidator.

    target set  => merge this company into the target's group.
    target NULL => keep this company separate (undo an automatic merge).
    One row per company (latest decision wins); applied by
    warn_v2/companies/merge.py both immediately (admin API) and nightly
    (consolidate_companies), so the heuristic recompute can't revert it.
    """

    __tablename__ = "company_merge_overrides"

    company_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True
    )
    target_company_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("companies.id", ondelete="CASCADE")
    )
    decided_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    note: Mapped[str | None] = mapped_column(Text)


class CompanyMergeSuggestion(Base):
    """A merge the entity-resolution model proposes, for an admin to decide.

    Written by ``warn-v2 ml-er-suggest`` (warn_v2/ml/er/suggest.py); nothing
    here touches ``canonical_company_id``. Accepting goes through the admin
    merge path (a ``CompanyMergeOverride``); rejecting only records the
    decision, so a rejected pair is never proposed again. Decided rows double
    as gold labels for the next evaluation.
    """

    __tablename__ = "company_merge_suggestions"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    target_company_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    score: Mapped[float] = mapped_column(Float, nullable=False)
    model_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # 'open' | 'accepted' | 'rejected'
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="open", server_default="open", index=True
    )
    decided_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("company_id", "target_company_id",
                         name="uq_company_merge_suggestions_pair"),
    )


class Notice(Base):
    __tablename__ = "notices"

    notice_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    state: Mapped[str] = mapped_column(String(2), nullable=False, index=True)
    employer: Mapped[str] = mapped_column(String(512), nullable=False)
    notice_date: Mapped[date | None] = mapped_column(Date, index=True)
    effective_date: Mapped[date | None] = mapped_column(Date, index=True)
    # True when effective_date is our estimate (notice_date + the state's
    # notice period, see warn_v2/notice_period.py), not a date from the source.
    effective_date_estimated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    layoff_count: Mapped[int | None] = mapped_column(Integer)
    closure_type: Mapped[str | None] = mapped_column(Text)
    # Normalized bucket derived from closure_type: 'Closure' | 'Layoff' | None.
    # See warn_v2.closure.normalize_closure_category.
    closure_category: Mapped[str | None] = mapped_column(String(16), index=True)
    # Free text the source publishes about the notice (IL: a supplemental
    # filing's description). Shown as-is, never parsed.
    notes: Mapped[str | None] = mapped_column(Text)
    # A supplemental filing that adds workers to an earlier notice (IL). Still a
    # WARN notice: counted in every total, only labelled and filterable.
    is_supplemental: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    # The source marks this filing as an update, extension or supplement of an
    # earlier notice for the same layoff (WV). Event grouping joins it to that
    # notice's event without the count check (warn_v2.pipeline.events).
    is_amendment: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Event grouping (warn_v2.pipeline.events): notices that restate one layoff
    # share event_id (the first notice's notice_id), and counted_layoffs is
    # what this notice adds to the event's workers. Worker totals sum
    # counted_layoffs, never layoff_count. Setting layoff_count through the ORM
    # copies it here (_sync_counted_layoffs) until the next grouping pass.
    event_id: Mapped[str | None] = mapped_column(String(64), index=True)
    counted_layoffs: Mapped[int | None] = mapped_column(Integer)
    # Jobs in the notice's county, and the year they were counted: the year
    # before the notice, or the nearest one published. A copy of reference data
    # (warn_v2.pipeline.county_impact keeps it current) so the notice list can
    # sort by county_impact_pct without a join.
    county_employment: Mapped[int | None] = mapped_column(Integer)
    county_employment_year: Mapped[int | None] = mapped_column(Integer)
    address: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(String(1024))
    raw_notice_url: Mapped[str | None] = mapped_column(String(1024))
    pdf_path: Mapped[str | None] = mapped_column(String(1024))
    # When the GA enricher last fetched this notice's TCSG entry page + attachment.
    # Set once a fetch succeeds (PDF stored, non-PDF extracted, or no attachment),
    # so already-processed notices drop out of the enricher's candidate set instead
    # of being re-fetched every nightly run (see warn_v2.scripts.enrich_ga).
    attachment_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    is_superseded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    scraped_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    company_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("companies.id", ondelete="SET NULL"), index=True
    )
    location_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("locations.id", ondelete="SET NULL")
    )

    company: Mapped[Company | None] = relationship("Company")
    location: Mapped[Location | None] = relationship("Location")
    occupations: Mapped[list[NoticeOccupation]] = relationship(
        "NoticeOccupation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="NoticeOccupation.count.desc()",
    )

    @hybrid_property
    def county_impact_pct(self) -> float | None:
        """layoff_count as a percentage of the county's jobs.

        None for the few sources' negative counts (typos), as without a count.
        """
        if self.layoff_count is None or self.layoff_count < 0 or not self.county_employment:
            return None
        return round(self.layoff_count * 100 / self.county_employment, 4)

    @county_impact_pct.inplace.expression
    @classmethod
    def _county_impact_pct_expr(cls) -> ColumnElement[float | None]:
        return case(
            (cls.layoff_count >= 0, cls.layoff_count * 100.0 / cls.county_employment)
        )

    __table_args__ = (
        Index("ix_notices_state_notice_date", "state", "notice_date"),
        # The notice list's default order (routes/notices.py and the
        # server-rendered /notices pages), so a page is an index range, not a
        # sort of the whole table. Postgres only: SQLite has no NULLS LAST in
        # an index, and the test database is tiny.
        Index(
            "ix_notices_newest_first",
            desc("notice_date").nulls_last(),
            desc("scraped_at"),
            "notice_id",
        ).ddl_if(dialect="postgresql"),
    )


@event.listens_for(Notice.layoff_count, "set")
def _sync_counted_layoffs(target: Notice, value: int | None, *_: object) -> None:
    """A count changed through the ORM counts in full until the next regroup.

    Never leaves a stale (lower) counted_layoffs behind a corrected count; the
    next assign_events pass trims it back if the notice restates its event.
    """
    target.counted_layoffs = value


class NoticeEventOverride(Base):
    """An admin's decision about one notice's event (warn_v2.pipeline.events).

    action 'split'   => the notice never joins an earlier event (a real new
                        layoff the rules took for a restatement).
    action 'join'    => the notice joins target_notice_id's event whatever the
                        rules say (a restatement the rules missed).
    action 'confirm' => reviewed: the notice restates target_notice_id's event
                        (the event it was in when confirmed). Changes nothing.
    One row per notice (latest decision wins). group_events applies them on
    every regroup, so the nightly recompute can't revert them. A join or
    confirm whose target is gone or superseded, or whose notice is no longer
    in the target's event, is stale: the review queue lists it again.
    """

    __tablename__ = "notice_event_overrides"

    notice_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("notices.notice_id", ondelete="CASCADE"), primary_key=True
    )
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    # SET NULL, not CASCADE: a deleted target leaves the decision visible as
    # stale rather than silently reverting it.
    target_notice_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("notices.notice_id", ondelete="SET NULL"), index=True
    )
    decided_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    note: Mapped[str | None] = mapped_column(Text)


class NoticeOccupation(Base):
    """One employer-filed job title + count from a notice's WARN letter.

    Parsed from the "Position Titles / Number Impacted" table many letter
    PDFs carry (see ``warn_v2.pdf_extract.extract_occupations``) — the
    actual eliminated roles, unlike the OEWS industry prior the API
    otherwise estimates from. Rows for a notice are written as a set
    (replace-on-re-extract), titles pre-merged so the unique constraint
    holds.
    """

    __tablename__ = "notice_occupations"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    notice_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("notices.notice_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    job_title: Mapped[str] = mapped_column(Text, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    extracted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "notice_id", "job_title", name="uq_notice_occupations_notice_title"
        ),
    )


class NoticeLetterFacts(Base):
    """What a language model read in a notice's filing letter (warn_v2.letters).

    One row per letter read, also when nothing was found, so it is not read
    again. ``applied`` is the provenance: the notice's own columns hold the
    letter's value only for the fields named there; everything else came from
    the state (or the regex rules). A state that publishes a count later
    replaces ours through the normal upsert, so for a field named here, the
    letter is the source as long as the two values agree.
    """

    __tablename__ = "notice_letter_facts"

    notice_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("notices.notice_id", ondelete="CASCADE"), primary_key=True
    )
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[str] = mapped_column(String(16), nullable=False)  # letters.facts.VERSION
    read_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # JSON of letters.facts.Facts: the checked values, the quote for each, and
    # what was dropped and why. Internal: not served by the API.
    facts: Mapped[str] = mapped_column(Text, nullable=False)
    # Comma-separated notice fields filled from this row; null = none.
    applied: Mapped[str | None] = mapped_column(Text)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NoticeSocialPost(Base):
    """One notice announced on one outbound channel (Bluesky, a webhook, ...).

    The composite primary key is the idempotency guard for
    ``warn-v2 post-alerts``: a notice is posted at most once per platform,
    and a row is written only after the platform accepted the post (see
    ``warn_v2.social.run``).
    """

    __tablename__ = "notice_social_posts"

    notice_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("notices.notice_id", ondelete="CASCADE"),
        primary_key=True,
    )
    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    external_post_id: Mapped[str | None] = mapped_column(String(256))
    posted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    payload: Mapped[str | None] = mapped_column(Text)  # JSON-encoded post body


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True, index=True)
    # Stored lowercase; login lookups normalize the same way.
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)  # argon2 PHC string
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="free", server_default="free"
    )
    # Values: 'admin' | 'enterprise' | 'paid' | 'free'. Plain String (no PG
    # ENUM) so SQLite tests work and adding roles needs no migration.
    # Null until the signup verification link is clicked; admin-provisioned
    # accounts (CLI create-user) are verified at creation. Gates key creation.
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set by the Stripe checkout webhook; the join key for subscription events.
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class UserSession(Base):
    """Server-side login session; the cookie holds the raw token, we store only its hash."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    token_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    user: Mapped[User] = relationship("User")


class AuthToken(Base):
    """Single-use emailed token: account verification or password reset.

    The email carries the raw token; we store only its sha256 (same design as
    sessions and API keys). Consumed on first use regardless of outcome.
    """

    __tablename__ = "auth_tokens"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)  # 'verify' | 'reset'
    token_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    user: Mapped[User] = relationship("User")


class ApiKey(Base):
    """Programmatic-access credential; the caller holds the raw key, we store only its hash.

    Keys don't expire; revocation is a soft timestamp (revoked_at) so the row —
    and any usage history hanging off it — survives for audit. The key's tier is
    always the owning user's current role, never a snapshot.
    """

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    key_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    # First characters of the raw key ("warn_a1b2c3d4") — the only part ever
    # shown again after creation, so users can tell their keys apart.
    prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship("User")


class ApiUsageDaily(Base):
    """Per-key daily request counter: quota enforcement + billing/abuse audit trail.

    One row per key per UTC day, upserted on every keyed request (see
    warn_v2.api.ratelimit). Rows survive key revocation (FK cascades only on
    key deletion, which never happens in normal operation).
    """

    __tablename__ = "api_usage_daily"

    key_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class AskBudget(Base):
    """What a UTC day's questions have cost, in millionths of a dollar, with the
    most that the running ones can still cost. See warn_v2.ask.budget."""

    __tablename__ = "ask_budget"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    microusd: Mapped[int] = mapped_column(BigInteger, nullable=False)


class AskQuestion(Base):
    """What one question used. Neither its text nor who asked is kept."""

    __tablename__ = "ask_questions"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    asked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    requests: Mapped[int] = mapped_column(Integer, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    microusd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    milliseconds: Mapped[int] = mapped_column(Integer, nullable=False)


class Subscription(Base):
    """Email alert subscription (double opt-in).

    A row is created unconfirmed; the confirm link sets ``confirmed_at`` and the
    ``last_notified_at`` watermark to "now" so the subscriber only receives
    notices discovered after they confirm. The digest job advances the watermark
    each run. Filters are optional — null means "any".
    """

    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    # Optional filters (mirror the notices query params). Null => no constraint.
    state: Mapped[str | None] = mapped_column(String(2))
    industry: Mapped[str | None] = mapped_column(String(8))  # NAICS sector id, e.g. "31-33"
    subsector: Mapped[str | None] = mapped_column(String(8))  # 3-digit NAICS, e.g. "311"
    employer_query: Mapped[str | None] = mapped_column(String(256))  # case-insensitive substring
    # Notices reporting fewer than this many affected workers are skipped. A
    # notice with no reported count never matches (see apply_notice_filters).
    min_layoffs: Mapped[int | None] = mapped_column(Integer)
    closure_category: Mapped[str | None] = mapped_column(String(16))  # Closure | Layoff | Non-WARN
    # "High-impact": the layoff is at least this percentage of the county's jobs
    # (Notice.county_impact_pct). Never matches a notice without that figure.
    min_county_pct: Mapped[float | None] = mapped_column(Float)
    frequency: Mapped[str] = mapped_column(
        String(16), nullable=False, default="daily", server_default="daily"
    )  # 'daily' | 'weekly' — see warn_v2.notifications.digest.is_due
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirm_token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    unsubscribe_token: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    # Deliberately separate from unsubscribe_token: that one travels in
    # List-Unsubscribe headers and is auto-fetched by mail providers, so it must
    # not also authorize reading/editing the address's other alerts.
    manage_token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    # Set when a verified account holder owns this address, so /account can list
    # it. Null for anonymous subscribers, which remain the common case.
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    # Watermark: only notices with scraped_at after this are sent in the next digest.
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SubscriptionNotice(Base):
    """A notice already emailed to a subscription, so no digest repeats it.

    The watermark alone can't tell: county-share alerts look back past it for
    notices whose county arrived late (notifications.digest.new_notices_for).
    """

    __tablename__ = "subscription_notices"

    subscription_id: Mapped[int] = mapped_column(
        BigIntPK, ForeignKey("subscriptions.id", ondelete="CASCADE"), primary_key=True
    )
    notice_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("notices.notice_id", ondelete="CASCADE"), primary_key=True
    )


# ScraperRun statuses that mean the run reached the source successfully
# (every consumer that gates on "ok" must accept both).
SCRAPER_SUCCESS_STATUSES = ("ok", "not_modified")


class ScraperRun(Base):
    __tablename__ = "scraper_runs"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    state: Mapped[str] = mapped_column(String(2), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rows_scraped: Mapped[int | None] = mapped_column(Integer)
    rows_new: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    # ok | not_modified | fetch_failed | parse_failed | validation_failed | storage_failed
    # not_modified is a success: the source was reachable but unchanged since the
    # last run (conditional GET), so parse/store were skipped (rows_scraped NULL).
    # backfill-historical / ingest-file chunk runs prefix theirs "backfill_"
    # (backfill_ok, backfill_fetch_failed, backfill_parse_failed) so live-scraper
    # health checks can tell a one-chunk slice from a whole-source run.
    error: Mapped[str | None] = mapped_column(Text)
    snapshot_path: Mapped[str | None] = mapped_column(String(1024))


class SourceCache(Base):
    """HTTP validators per source-file URL, for conditional GETs.

    Written by ``warn_v2.scrapers.http_cache.conditional_get``. ``fetched_at``
    is the last time a full body was downloaded (NOT bumped on 304s — the
    staleness guard forces a periodic full download to distrust long 304
    streaks from broken servers). ``state`` lets the runner invalidate a
    state's rows when a run fails after fetch (content fetched ≠ ingested).
    """

    __tablename__ = "source_cache"

    url: Mapped[str] = mapped_column(String(1024), primary_key=True)
    state: Mapped[str] = mapped_column(String(2), nullable=False, index=True)
    etag: Mapped[str | None] = mapped_column(String(256))
    last_modified: Mapped[str | None] = mapped_column(String(128))  # raw header, echoed verbatim
    content_hash: Mapped[str | None] = mapped_column(String(64))  # sha256 hex of the body
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SourceCheck(Base):
    """Latest snapshot of a state's human landing page, for source-drift detection.

    Written by ``warn-v2 check-sources`` (also run at the end of ``scrape-all``,
    see ``warn_v2.observability.freshness``). One row per state: the page's final
    URL after redirects and its sorted set of data-file links. ``changed_at`` is
    the last time either changed (NULL until the first change after the
    baseline); ``added_links`` (JSON list) are the links that change introduced.
    A failed fetch only sets ``last_error`` and keeps the stored snapshot.
    """

    __tablename__ = "source_checks"

    state: Mapped[str] = mapped_column(String(2), primary_key=True)
    landing_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    final_url: Mapped[str | None] = mapped_column(String(1024))
    links_hash: Mapped[str | None] = mapped_column(String(64))  # sha256 hex of `links`
    links: Mapped[str | None] = mapped_column(Text)  # JSON list, sorted
    added_links: Mapped[str | None] = mapped_column(Text)  # JSON list
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class CrossCheckRun(Base):
    """One source-cross-check pass for a state: live page vs. stored notices.

    Written by ``warn-v2 cross-check`` (see scripts/cross_check.py). The counts
    are the alertable signal — sustained ``missing_from_db`` on a state means we
    stopped capturing rows the source still publishes. ``sample`` holds a small
    JSON slice of the drift rows for triage, not a full mirror.
    """

    __tablename__ = "cross_check_runs"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    state: Mapped[str] = mapped_column(String(2), nullable=False, index=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    # ok | fetch_failed | parse_failed | empty | blocked
    live_rows: Mapped[int | None] = mapped_column(Integer)
    db_active: Mapped[int | None] = mapped_column(Integer)
    missing_from_db: Mapped[int | None] = mapped_column(Integer)
    extra_in_db: Mapped[int | None] = mapped_column(Integer)
    sample: Mapped[str | None] = mapped_column(Text)


class CountyEmployment(Base):
    """Jobs per county and year (BLS QCEW annual average), newest years only.

    Upserted weekly by ``fetch-bls``. Overrides the bundled 1990-on history
    file; warn_v2.geo.county_employment merges the two.
    """

    __tablename__ = "county_employment"

    # "{STATE}|{county}", see warn_v2.geo.county_employment.normalize_key.
    county_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    year: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    employment: Mapped[int] = mapped_column(Integer, nullable=False)


class BlsSeries(Base):
    """One observation of one BLS timeseries: (series_id, month) -> value.

    Backs the indicator charts that sit under the layoff time series, filled by
    ``warn-v2 fetch-bls``. Rows are keyed by the raw BLS series id rather than
    by (dataset, area, measure) because the fetcher already returns them that
    way, so the upsert needs no mapping layer and a series we stop charting is
    inert rather than orphaned. The id layouts live in
    ``warn_v2.labor.catalog``, which is the only module that builds them.

    ``value``'s unit depends on the series — a percent for unemployment rates,
    thousands of jobs for CES levels and JOLTS flows — so callers must resolve
    it through the catalog rather than assuming. Values are revised in place:
    BLS re-benchmarks, so a refetch updates an existing row.
    """

    __tablename__ = "bls_series"

    series_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    period: Mapped[str] = mapped_column(String(7), primary_key=True)  # "YYYY-MM"
    value: Mapped[float] = mapped_column(Float, nullable=False)


class MlModelRun(Base):
    """One weekly training run of an ML model (see warn_v2/ml/train.py).

    Every run backtests a challenger and records why it was or wasn't
    promoted; the latest promoted run is the champion that scores. ``metrics``
    is the JSON the collector reads for the warn_ml_* gauges (backtest
    PR-AUC/ECE, score PSI vs training, realized PR-AUC of matured scores).
    """

    __tablename__ = "ml_model_runs"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    model: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    code_version: Mapped[str | None] = mapped_column(String(128))  # image tag
    data_as_of: Mapped[date] = mapped_column(Date, nullable=False)
    algorithm: Mapped[str] = mapped_column(String(16), nullable=False)
    promoted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    metrics: Mapped[str] = mapped_column(Text, nullable=False)  # JSON


class RepeatRiskScore(Base):
    """The champion's repeat-layoff probability for one employer event.

    Features are fixed at the event's t0, so a model version scores an event
    once; later runs of the same version only add new events. Rows are kept
    after the horizon closes — they are what realized performance is graded on.
    """

    __tablename__ = "repeat_risk_scores"

    model_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    company_key: Mapped[str] = mapped_column(String(600), primary_key=True)
    event_start: Mapped[date] = mapped_column(Date, primary_key=True)
    company_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    # The model's own history feature at t0 — 0 means a first-time filer, for
    # whom the model is near chance, so readers show no number. Rows written
    # before this column existed read as 0: no number, the cautious default.
    prior_events: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    scored_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
