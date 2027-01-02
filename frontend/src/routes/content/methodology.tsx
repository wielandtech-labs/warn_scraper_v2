import { ContentPage } from "./ContentPage";

export function MethodologyPage() {
  return (
    <ContentPage
      title="Methodology & data sources"
      docTitle="Methodology & Data Sources — WARN Layoff Database — WARN Index"
      intro="How we collect, clean, standardize, and enrich the nationwide WARN layoff database."
    >
      <h2>Where the data comes from</h2>
      <p>
        Every notice originates from an official <strong>state labor-agency WARN
        listing</strong>. We run automated scrapers against each state's published
        source and store a snapshot of the original filing, linking back to it from
        every record.
      </p>

      <h2>How often it updates</h2>
      <p>
        Scrapers run <strong>daily</strong>. A notice is recorded the first time we
        see it; later runs fill in fields that were initially blank without creating
        duplicates. When a state republishes a corrected filing, the superseded
        record is flagged and excluded from totals.
      </p>

      <h2>Cleaning & de-duplication</h2>
      <ul>
        <li>
          Employer names are normalized (store numbers, "dba" aliases, and facility
          descriptors stripped) so the same company isn't counted under many spellings.
        </li>
        <li>
          Layoffs are categorized as a <strong>closure</strong> or a{" "}
          <strong>layoff</strong> from the state's raw description.
        </li>
        <li>
          Duplicate company records are consolidated, and related entities are grouped
          into corporate families where ownership data supports it.
        </li>
      </ul>

      <h2 id="events">One layoff, many filings</h2>
      <p>
        Employers often file more than once for the same layoff: amendments,
        extensions, and rolling closures that send a new letter every few months
        restating the site's whole headcount. Adding those up would count the same
        workers many times, so we group them into one event and{" "}
        <strong>count each layoff's workers once</strong>. Every filing stays listed.
      </p>
      <p>
        The grouping follows fixed rules, the same for every state. A notice joins an
        earlier one when it is from the same employer at the same site (the same city
        with a matching ZIP code or street address), is filed after
        the event's first notice and no more than 180 days after its latest, and either
        the state marks it as an amendment or both list at least 25 workers and its
        count is within 15% of the event's largest so far.
        A later notice then adds only the workers above the event's largest count so
        far, usually none. Most matches are restatements; a repeat layoff of the same
        size at the same site can occasionally be grouped too, and we correct those
        by hand when we find them. Downloads include <code>event_id</code> and{" "}
        <code>counted_layoffs</code> so you can count the same way.
      </p>

      <h2>Enrichment</h2>
      <p>
        Where possible we attach industry classification (NAICS/SIC), a website, and
        corporate-hierarchy context to each employer, using a tiered cascade of
        public and licensed sources with a confidence score on each match. Low-
        confidence matches are held back rather than shown.
      </p>

      <h2>Geocoding</h2>
      <p>
        Work-site locations are geocoded for the <a href="/map">map</a> using a
        fallback chain — exact address, then ZIP, city, or county centroid — and each
        point records which method produced it. Results outside the filing state are
        rejected.
      </p>

      <h2 id="county-jobs">Share of jobs in the county</h2>
      <p>
        For each notice with a worker count and a known county, we show the affected
        workers as a percentage of <strong>all jobs in that county the year before the
        notice</strong>. The job figures are annual averages from the Bureau of Labor
        Statistics' Quarterly Census of Employment and Wages, which reaches back to 1990.
        Using the year before keeps the layoff itself out of the figure it is compared
        with. BLS publishes each year the following summer; until then, new notices use
        the latest year available, and are updated when it arrives. Each notice shows
        which year it uses.
      </p>
      <p>
        Two limits. A state sometimes files one notice for workers at many sites under a
        single county, which overstates that county's share. And BLS has reported
        Connecticut by its nine planning regions only since 2024, so older Connecticut
        notices are measured against 2024 jobs.
      </p>

      <h2 id="news">What led to this?</h2>
      <p>
        State notices rarely say why jobs are being cut. For companies with
        notices since 2020 we look for headlines about layoffs, closures, relocations, new or
        expanded facilities, restructuring, mergers, bankruptcies, strikes and tariffs, on the
        company's own website, in its reports to the Securities and Exchange Commission
        (public companies only, recent notices) and in the news lists of the{" "}
        <a href="https://www.gdeltproject.org/" target="_blank" rel="noreferrer">GDELT Project</a>.
        A cause can come years before a notice, so a notice shows stories from any time
        before it was filed (the news lists start in 2020) and up to three months after, in
        date order. The timeline also has the company's earlier notices, and what its own
        letter to the state or its report to the SEC says. A headline that names another
        place than the notice's is marked with that place. Matching is automatic, by company name, place and date, and a language
        model then takes out news stories that seem to be about something else. A story can still
        be about another site or a different decision, and it is{" "}
        <strong>not a stated reason for the layoff</strong>. Only the employer's own words,
        shown as a quote, can be one. News links often stop working, so
        each news story also links to the Internet Archive, which has a copy of most of them.
      </p>

      <h2>Corrections</h2>
      <p>
        Found something wrong? The original state filing linked on each notice is the
        source of truth; let us know via the <a href="/about">About</a> page and we'll
        review it.
      </p>
    </ContentPage>
  );
}
