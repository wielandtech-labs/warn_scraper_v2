// Hand-written TypeScript mirrors of warn_v2/api/schemas.py and stats.py.
// Keep in sync when the API schema changes. (A follow-up will wire
// openapi-typescript codegen into CI to make drift impossible.)

export interface LocationOut {
  id: number;
  city: string | null;
  county: string | null;
  state: string;
  zip: string | null;
  lat: number | null;
  lon: number | null;
}

export interface CompanyOut {
  id: number;
  name: string;
  sic_code: string | null;
  sic_desc: string | null;
  naics_code: string | null;
  naics_desc: string | null;
  website: string | null;
  // /api/logos/{id} has something to try (admin-set logo or site icon).
  has_logo: boolean;
  enriched_at: string | null;
  enrichment_confidence: number | null;
  enrichment_source: "provider" | "edgar" | "claude" | null;
  // Workers affected (rolled up over merged dupes, superseded excluded).
  // Computed only by the companies list endpoint; null elsewhere.
  layoff_total?: number | null;
  // Set when this row is a duplicate consolidated into another company.
  canonical_company_id?: number | null;
  // Provider enrichment fields — present only for paid sessions and above; the API
  // omits the keys entirely for anonymous/free viewers. Raw unique identifiers
  // are enterprise/admin only.
  unique_id?: string | null;
  parent_unique_id?: string | null;
  parent_company_name?: string | null;
  global_ultimate_name?: string | null;
  hq_address?: string | null;
  employee_count?: number | null;
}

export interface AuthUser {
  email: string;
  role: "admin" | "enterprise" | "paid" | "free";
}

export interface ApiKeyOut {
  id: number;
  prefix: string;
  name: string | null;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
}

/** POST /api/keys response — `key` is the raw value, shown exactly once. */
export interface ApiKeyCreatedOut extends ApiKeyOut {
  key: string;
}

export interface KeyUsageOut {
  prefix: string;
  name: string | null;
  today: number;
}

export interface UsageOut {
  tier: string;
  per_minute_limit: number | null;
  daily_limit: number | null;
  today: number;
  keys: KeyUsageOut[];
}

export interface NoticeOut {
  notice_id: string;
  state: string;
  employer: string;
  notice_date: string | null;
  effective_date: string | null;
  // True when effective_date is our estimate (notice date + the state's
  // minimum notice period) because the filing gave none.
  effective_date_estimated: boolean;
  layoff_count: number | null;
  closure_type: string | null;
  closure_category: string | null;
  // Free text the state published about the notice (plain text, not HTML).
  notes: string | null;
  // A supplemental filing (IL) adding workers to an earlier notice.
  is_supplemental: boolean;
  // The state marks this filing as an update of an earlier notice (WV).
  is_amendment: boolean;
  // Filings that restate one layoff share event_id (the first notice's id);
  // counted_layoffs is what this filing adds to worker totals.
  event_id: string | null;
  counted_layoffs: number | null;
  // Jobs in the notice's county in county_employment_year (BLS QCEW), and
  // layoff_count as a percentage of them. Null without a matched county.
  county_employment: number | null;
  county_employment_year: number | null;
  county_impact_pct: number | null;
  address: string | null;
  source_url: string | null;
  raw_notice_url: string | null;
  pdf_path: string | null;
  scraped_at: string;
  company: CompanyOut | null;
  location: LocationOut | null;
}

// One occupation in a layoff cohort. Two sources (see the parent's
// source/occupation_source field): "employer_filing" rows are actual job
// titles + counts parsed from the WARN letter's positions table;
// "oews_estimate" rows apply the national OEWS staffing pattern to the
// notice's layoff count — a statistical prior, not data about the actual
// affected roles.
export interface OccupationEstimate {
  soc_code: string | null; // null for employer_filing rows (free-text titles)
  title: string;
  pct: number; // share of industry employment (OEWS) or of the filing's total
  estimate: number | null; // workers; exact for employer_filing rows
}

export type OccupationSource = "employer_filing" | "oews_estimate";

// /radar/calendar — one month of layoffs by the day they take effect.
export interface CalendarNoticeOut {
  notice_id: string;
  employer: string;
  company_id: number | null;
  has_logo: boolean;
  state: string;
  city: string | null;
  county: string | null;
  notice_date: string | null;
  effective_date_estimated: boolean;
  layoff_count: number | null;
  closure_category: string | null;
}

export interface CalendarDayOut {
  date: string;
  workers: number; // a re-filed layoff counts once
  notices: CalendarNoticeOut[]; // largest first
}

export interface RadarCalendarOut {
  month: string; // YYYY-MM
  today: string;
  upcoming_notices: number; // from today on
  upcoming_workers: number;
  months: { month: string; notices: number; workers: number }[]; // this month on
  days: CalendarDayOut[]; // only days with a notice
}

// /notices/{id}/occupation-mix — the full occupation mix (filed or estimated).
export interface OccupationMixOut {
  notice_id: string;
  available: boolean;
  reason: "no_naics" | "no_pattern" | null;
  source: OccupationSource | null; // null when unavailable
  naics_code: string | null;
  matched_naics: string | null;
  match_level: "4-digit" | "3-digit" | "sector" | null;
  industry_title: string | null;
  coverage_pct: number | null;
  layoff_count: number | null;
  oews_vintage: string | null;
  occupations: OccupationEstimate[];
}

export interface ScraperRunOut {
  id: number;
  state: string;
  started_at: string;
  finished_at: string | null;
  rows_scraped: number | null;
  rows_new: number | null;
  status: string;
  error: string | null;
}

// /scraper-runs/status — per-state scraper health for the status page.
export interface StateStatusOut {
  state: string;
  last_run_at: string;
  last_status: string;
  last_finished_at: string | null;
  rows_scraped: number | null;
  rows_new: number | null;
  error: string | null;
  last_success_at: string | null;
  first_notice_date: string | null;
  last_notice_date: string | null;
  /** first_notice_date minus isolated stray early rows: where the archive
   *  really starts. */
  coverage_start: string | null;
  /** The most recently scraped notice (newest first-seen among notices
   *  dated within the past year); all null when there is none. */
  latest_notice_id: string | null;
  latest_notice_employer: string | null;
  latest_notice_date: string | null;
  latest_notice_seen_at: string | null;
}

export interface Page<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

// /search responses
export interface SearchCompanyOut {
  id: number;
  name: string;
}

export interface SearchNoticeOut {
  notice_id: string;
  employer: string;
  state: string;
  notice_date: string | null;
}

export interface SearchResults {
  companies: SearchCompanyOut[];
  notices: SearchNoticeOut[];
}

// /stats responses
export interface StateStat {
  state: string;
  notice_count: number;
  layoff_total: number;
}

export interface MonthStat {
  month: string; // "YYYY-MM"
  notice_count: number;
  layoff_total: number;
  // Pace projection for the current, incomplete month; set only on the final
  // row when it is the current month, null on complete periods.
  projected_notice_count?: number | null;
  projected_layoff_total?: number | null;
}

export interface PeriodStat {
  period: string; // "YYYY-MM-DD" for day buckets, "YYYY-MM" for month buckets
  notice_count: number;
  layoff_total: number;
  // Pace projection for the current, incomplete month/year; set only on the
  // final row when it is the current period, always null for day buckets.
  projected_notice_count?: number | null;
  projected_layoff_total?: number | null;
}

export interface EmployerStat {
  employer: string;
  company_id: number | null;
  notice_count: number;
  layoff_total: number;
}

// One county ranked by layoffs as a share of its jobs (BLS QCEW).
export interface CountyImpactStat {
  state: string;
  county: string; // display name, legal-type suffix stripped ("Sedgwick")
  notice_count: number;
  layoff_total: number;
  employment_base: number;
  impact_pct: number; // layoff_total / employment_base * 100
  employment_year: number | null;
  employment_source: string | null;
}

// A member of a corporate family (siblings sharing a parent). Anonymous by
// design — identified only by the member WARN company, never the provider parent name.
export interface FamilyMemberOut {
  company_id: number;
  name: string;
  notice_count: number;
  layoff_total: number;
  is_self: boolean;
}

// Another employer near a company (warn_v2/api/schemas.py). Its counts cover
// the shared scope only: the city for `nearby`, the state for `same_industry`.
export interface RelatedCompanyOut {
  company_id: number;
  name: string;
  notice_count: number;
  layoff_total: number;
  last_notice: string | null;
}

export interface CompanyRelatedOut {
  place: string | null; // "Newark, NJ"
  nearby: RelatedCompanyOut[];
  state: string | null;
  industry: string | null;
  same_industry: RelatedCompanyOut[];
}

// Historical-pattern risk that the employer files another WARN notice within
// 12 months of its latest filing (warn_v2/ml/serve.py). The endpoint 404s
// while the feature is dark; "insufficient_history" carries no number on
// purpose — the model is near chance for first-time filers.
export interface RepeatRiskOut {
  status: "scored" | "insufficient_history" | "no_open_event" | "unavailable";
  tier: "low" | "moderate" | "high" | null;
  probability: number | null;
  base_rate: number | null;
  event_start: string | null;
  horizon_end: string | null;
  model_version: string | null;
  scored_at: string | null;
}

// A company row consolidated into another (duplicate or store variant).
export interface MergedMemberOut {
  company_id: number;
  name: string;
  notice_count: number;
  layoff_total: number;
}

export interface MergeResult {
  canonical_id: number; // the group's root after the change (its name is the label)
  updated: number;
}

/** One side of an entity-resolution merge suggestion: a company's current group. */
export interface SuggestionSide {
  id: number;
  name: string;
  root_id: number; // current group; differs from id once merged elsewhere
  notices: number;
  states: string[];
}

/** A merge the entity-resolution model proposes (admin queue). */
export interface MergeSuggestionOut {
  id: number;
  company: SuggestionSide; // merged into…
  target: SuggestionSide; // …this one's group
  score: number;
  model_version: string;
  status: "open" | "accepted" | "rejected";
  created_at: string;
}

export interface ParentGroupStat {
  representative_company_id: number;
  representative_company_name: string;
  member_count: number;
  notice_count: number;
  layoff_total: number;
}

export interface SubsectorStat {
  code: string; // 3-digit NAICS subsector, e.g. "311"
  name: string;
  notice_count: number;
  layoff_total: number;
}

export interface IndustryStat {
  sector: string; // NAICS sector id, e.g. "31-33"
  name: string;
  notice_count: number;
  layoff_total: number;
  subsectors: SubsectorStat[];
}

// /reports/industries — per-NAICS-sector scorecard summary, worst score first.
export interface IndustryScorecard {
  sector: string; // NAICS sector id, e.g. "31-33"
  sector_name: string;
  score: number | null; // 0-100, higher = healthier; null below the data threshold
  grade: string; // "A".."F" or "N/A"
  cur_layoffs: number;
  prior_layoffs: number;
  cur_notices: number;
  delta_pct: number | null;
  generated_at: string;
}

// /reports/forecasts/{state} — a 6-month statistical outlook, built weekly
// alongside the sentiment reports (see warn_v2.reports.forecast).
export interface ForecastPointOut {
  month: string; // "YYYY-MM"
  notice_count: number;
  notice_count_lo: number;
  notice_count_hi: number;
  layoff_total: number;
  layoff_total_lo: number;
  layoff_total_hi: number;
}

/* One period of a BLS indicator dataset. `values` is a measure -> number map
   rather than fixed fields because the datasets carry different measures
   (u3/u6, employment, layoffs/openings/quits) and one chart component renders
   all of them; measures with no data in a period are absent, not null. */
export interface IndicatorStat {
  period: string; // "YYYY-MM" for month buckets, "YYYY" for year buckets
  values: Record<string, number>;
}

export type IndicatorDataset = "unemployment" | "payrolls" | "jolts";

export interface ForecastOut {
  state: string; // state code or "US"
  model: "ets-seasonal" | "ets-trend" | "ets-level";
  history_months: number;
  last_history_month: string; // "YYYY-MM"
  generated_at: string;
  points: ForecastPointOut[]; // 6 months, oldest first
}

// /reports/{state}/forecast-record — published estimates next to the counts
// recorded since. Actuals are null while the month is still running.
export interface EstimateCheck extends ForecastPointOut {
  status: "pending" | "preliminary" | "settled";
  actual_notice_count: number | null;
  actual_layoff_total: number | null;
  layoffs_in_range: boolean | null;
}

export interface ForecastRecord {
  state: string;
  settled_after_days: number;
  settled: number; // settled job-loss estimates, over all editions
  in_range: number; // how many of those fell inside their 80% range
  editions: { published_on: string; points: EstimateCheck[] }[]; // newest first
  // Weekly forecasts recomputed from database backups; not in the tally. Newest first.
  rebuilt: { as_of: string; points: EstimateCheck[] }[];
}

// ---------- Email alerts ----------

/** The search criteria of one alert. Null/omitted means "no constraint".
 *  Mirrors AlertFilters in warn_v2/api/routes/subscriptions.py — the update
 *  endpoint replaces the whole set, so always send every field. */
export interface AlertFilters {
  state?: string | null;
  industry?: string | null;
  subsector?: string | null;
  employer_query?: string | null;
  min_layoffs?: number | null;
  closure_category?: string | null;
  /** At least this percentage of the county's jobs ("high-impact"). */
  min_county_pct?: number | null;
  frequency?: "daily" | "weekly";
}

// /subscriptions/manage — one alert as the management page sees it. Tokens are
// never returned.
export interface SubscriptionOut extends AlertFilters {
  id: number;
  email: string;
  frequency: "daily" | "weekly";
  scope: string; // human label, the same one used in digest subjects
  confirmed: boolean;
  created_at: string | null;
  last_notified_at: string | null;
}

// ---------- Outlook (GET /api/reports/outlook, written weekly) ----------

/** One jurisdiction's (or sector's) trend test. Sector rows carry no
 *  last_month or layoff fit. */
export interface OutlookTrendRow {
  code: string;
  name: string;
  pct_per_year: number;
  ci_lo_pct: number;
  ci_hi_pct: number;
  t: number;
  p: number;
  q: number;
  months: number;
  notices: number;
  last_month?: string;
  layoffs_pct_per_year: number | null;
  layoffs_t: number | null;
  shrunk_pct?: number;
  shrunk_z?: number;
}

/** A random-effects pooled estimate across states. */
export interface OutlookPooled {
  pct: number;
  ci_lo_pct: number;
  ci_hi_pct: number;
  z: number;
  tau_pct: number;
  n_states: number;
}

export interface OutlookLinkRow {
  code: string;
  name: string;
  pct: number; // % change in notices per 1-point rise in unemployment
  ci_lo_pct: number;
  ci_hi_pct: number;
  t: number;
  p: number;
  q: number;
  months: number;
}

export interface OutlookClaim {
  id: string;
  horizon: "near" | "mid" | "long";
  kind: string;
  subject: string;
  statement: string;
  effect_pct: number;
  ci_lo_pct: number;
  ci_hi_pct: number;
  q: number | null;
  confidence: "high" | "medium" | "watch";
}

export interface Outlook {
  schema: number;
  as_of: string;
  window: { first_month: string | null; last_month: string | null; months: number };
  method: Record<string, string | number>;
  trends: {
    states: OutlookTrendRow[];
    excluded: Record<string, string>;
    pooled: OutlookPooled | null;
  };
  sectors: OutlookTrendRow[];
  unemployment_link: {
    regressor: string;
    first_month: string;
    last_month: string;
    states: OutlookLinkRow[];
    pooled: OutlookPooled | null;
    pooled_ex_2020: OutlookPooled | null;
  } | null;
  claims: OutlookClaim[];
}

// A company's filing history at a glance (merged dupes rolled up).
export interface CompanySummaryOut {
  notice_count: number;
  layoff_total: number;
  counted_notices: number; // 0 => worker counts not published
  first_notice: string | null;
  last_notice: string | null;
  by_year: { year: number; notice_count: number; layoff_total: number }[];
  by_state: { state: string; notice_count: number; layoff_total: number }[];
}

/** A story as the admin routes return it. */
export interface ArticleOut {
  id: number;
  url: string;
  title: string;
  topic: string;
  source: "company" | "news" | "sec";
  source_name: string;
  published_on: string;
}

/** One dated thing on a timeline (GET /api/notices/{id}/timeline and
 *  /api/companies/{id}/timeline), oldest first. */
export interface TimelineStepOut {
  kind: "news" | "company" | "sec" | "letter" | "notice";
  date: string;
  title: string;
  url: string; // a path on this site for a notice or a letter
  text: string | null; // from the SEC report or the letter
  source_name: string | null;
  topic: string | null;
  article_id: number | null;
  workers: number | null;
  elsewhere: string | null; // another place that the headline names
  top: boolean; // shown before "Show more"
  current: boolean; // the notice itself
}

/** One filing in a notice's event (GET /api/notices/{id}/event). */
export interface EventNoticeOut {
  notice_id: string;
  notice_date: string | null;
  layoff_count: number | null;
  counted_layoffs: number | null;
  is_amendment: boolean;
}

/** The filings that restate one layoff, oldest first. */
export interface NoticeEventOut {
  event_id: string;
  notice_count: number;
  counted_layoffs: number;
  first_notice: string | null;
  last_notice: string | null;
  notices: EventNoticeOut[];
}

/** A notice the count rule joined to an earlier one (GET /api/admin/events/review). */
export interface EventReviewItem {
  notice_id: string;
  state: string;
  employer: string;
  city: string | null;
  notice_date: string | null;
  layoff_count: number | null;
  counted_layoffs: number | null;
  restated: number;
  anchor: { notice_id: string; notice_date: string | null; layoff_count: number | null };
  // An earlier join/confirm that no longer matches (target gone, or regrouped).
  stale_action: "join" | "confirm" | null;
}

export type EventOverrideAction = "split" | "join" | "confirm";

/** Whether questions can be asked now, and if not, why. */
export interface AskStatus {
  available: boolean;
  message: string | null;
}

export interface AnswerOut {
  answered: boolean;
  /** Markdown; its links were checked by the server. */
  answer: string;
  sources: { url: string; label: string }[];
  data_as_of: string | null;
}
