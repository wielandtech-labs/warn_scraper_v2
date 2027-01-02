import type { ReactNode } from "react";

import { ContentPage } from "./ContentPage";

const REPO = "https://github.com/wielandtech-labs/warn_scraper_v2";

/** A file (or pull request) in the repository: where a figure comes from. */
function Src({ path, children }: { path: string; children: ReactNode }) {
  const kind = path.startsWith("pull/") ? "" : "blob/main/";
  return (
    <a href={`${REPO}/${kind}${path}`} target="_blank" rel="noreferrer">
      {children}
    </a>
  );
}

const TH = "py-1 pr-4 text-left font-semibold";
const TD = "py-1 pr-4 tabular-nums";

export function HowItsBuiltPage() {
  return (
    <ContentPage
      title="How it's built"
      docTitle="How WARN Index Is Built: Scrapers, Models and Checks — WARN Index"
      intro="How notices get from state websites into one dataset, how we notice when a source breaks, and how well the statistics and the AI hold up when tested."
    >
      <p>
        The code is <a href={REPO}>open source</a>, and each section links to the file or
        report behind its figures. For the rules the data follows, see the{" "}
        <a href="/methodology">methodology</a>.
      </p>

      <h2 id="pipeline">From state site to dataset</h2>
      <ol className="list-decimal pl-6">
        <li>
          <strong>Fetch.</strong> 47 states and DC publish a usable list, each in its own
          way: web tables, PDFs, spreadsheets, search forms. Each has one small module with a{" "}
          <code>fetch()</code> that downloads and a <code>parse()</code> that reads. Most run
          daily. Arkansas, New Hampshire and Wyoming{" "}
          <Src path="docs/deferred-states.md">publish no usable list</Src>.
        </li>
        <li>
          <strong>Validate.</strong> A run is{" "}
          <Src path="warn_v2/pipeline/validate.py">rejected</Src> if it has too few or too many
          rows for that state, or if required fields are often blank. Nothing from a rejected run
          is stored.
        </li>
        <li>
          <strong>Store and de-duplicate.</strong> Notices go into a Postgres database. Filings
          that restate an earlier layoff are{" "}
          <a href="/methodology#events">grouped, so its workers count once</a>.
        </li>
        <li>
          <strong>Add context.</strong> Places are geocoded. Employers get an industry code and a
          website from public sources and a commercial company-data provider. The provider's
          licensed fields, such as headcounts and parent companies, are{" "}
          <Src path="warn_v2/scripts/export_public_mirror.py">left out of the public dataset</Src>.
        </li>
        <li>
          <strong>Publish.</strong> The same database feeds this site, the{" "}
          <a href="/api-docs">API</a>, email alerts and a weekly snapshot on{" "}
          <a href="https://huggingface.co/datasets/warn-index/us-warn-layoffs">Hugging Face</a> and{" "}
          <a href="https://www.kaggle.com/datasets/warnindex/us-warn-act-layoff-notices-1989-2026">
            Kaggle
          </a>
          .
        </li>
      </ol>

      <h2 id="broken-scrapers">Finding broken scrapers</h2>
      <p>
        When a page changes and <code>parse()</code> fails, the run is marked as failed and the
        raw file is saved, so a fix can be tested on the exact bytes that broke it. The{" "}
        <a href="/status">status page</a> shows each state's last successful run.
      </p>
      <p>
        The harder case is a scraper that succeeds while reading the wrong file: the state has
        moved its list, and the old address still serves an old copy.{" "}
        <Src path="warn_v2/observability/freshness.py">Two checks</Src> look for that:
      </p>
      <ul>
        <li>
          <strong>Silence.</strong> From a state's filings over a year, we work out how likely its
          current quiet spell is by chance, and flag it below 1%. States post in batches, so we
          assume at most two postings a week. That means a flag takes at least 16 quiet days. For
          states that file rarely, the flag waits for 60 days or three times the usual gap,
          whichever is longer.
        </li>
        <li>
          <strong>Drift.</strong> Every night we record which data files each state's page links
          to. If the links change and no new notice follows within 36 hours, the state is flagged.
        </li>
      </ul>
      <p>
        A flag means "look", not "broken": some states really are quiet. The current flags are
        public at <a href="/api/freshness">/api/freshness</a>.
      </p>

      <h2 id="repair">Repairing them</h2>
      <p>
        Every day an AI coding agent follows a{" "}
        <Src path=".claude/commands/heal-scraper.md">written procedure</Src>: reproduce the
        failure on the live site, fix the parser, and run the tests, including a saved sample of
        the state's older format. It then opens a pull request. It never merges one; a person
        decides. If a site blocks us, the agent stops and leaves what to do to a person.
      </p>
      <p>
        To see how far to trust this, we turned 26 real breaks from our own history into a{" "}
        <Src path="benchmarks/scraper_repair/README.md">benchmark with hidden tests</Src>. On
        January 1, 2027, with one attempt each, Claude Opus 5.6 fixed 26 of 26 and Claude Haiku
        5.5 fixed 24. Before we corrected four checks that had failed valid fixes, the scores were
        23 and 21. The original fixes are public, so a model may have seen some of them in
        training.
      </p>

      <h2 id="repeat-layoffs">Predicting repeat layoffs</h2>
      <p>
        On some company pages we estimate the chance that an employer who just filed will start
        another round of filings 1 to 12 months later. About one in five does. Since January 2027
        this comes from a survival model, which also learns from filings whose year isn't over yet.
        It is retrained weekly. Unless noted, the figures are from the January 2, 2027 backtest in
        the <Src path="docs/ml/repeat-risk-model-card.md">model card</Src>.{" "}
        <a href="/api/reports/repeat-risk">The latest weekly results</a> are public.
      </p>
      <p>
        <strong>How it is tested.</strong> For each year from 2010 to 2025, the model learns only
        from what was known on January 1, then predicts that year. The bar is the best simple rule
        we found: rank employers by how many times they have filed before.
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="pb-2 text-left">
            Ranking quality over 16 test years. PR-AUC is higher when employers that did file
            again are ranked first; 1 is perfect.
          </caption>
          <thead>
            <tr>
              <th scope="col" className={TH}>Method</th>
              <th scope="col" className={TH}>PR-AUC</th>
              <th scope="col" className={TH}>95% interval</th>
              <th scope="col" className={TH}>Filed again, top 10%</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td className={TD}>Count of earlier filings (simple rule)</td>
              <td className={TD}>0.588</td>
              <td className={TD}>0.549 to 0.625</td>
              <td className={TD}>75%</td>
            </tr>
            <tr>
              <td className={TD}>Our model</td>
              <td className={TD}>0.630</td>
              <td className={TD}>0.590 to 0.665</td>
              <td className={TD}>77%</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p>
        The simple rule is hard to beat: most of the signal is in how often an employer has filed
        before. What the model adds is a probability, and that can be checked too.
      </p>
      <p>
        <strong>Calibration.</strong> We sort the predictions into ten equal groups and compare
        each with what happened. On average they are 1.4 percentage points apart. The highest
        scores run a little too high: where the model said 81%, 77% filed again.
      </p>
      <p>
        <strong>Where it fails: first-time filers.</strong> With no history to go on, a model has
        little to work with. In the{" "}
        <Src path="docs/ml/repeat-risk-backtest-2026-10-12.md">October 2026 backtest</Src> of the
        previous model, they were about two thirds of the cases, and it barely beat guessing
        (PR-AUC 0.111, where guessing gets 0.079). Their pages say there is not enough history and
        show no number.
      </p>

      <h2 id="ai">Where AI is used, and what checks it</h2>
      <ul>
        <li>
          <strong>Code.</strong> Much of the code, including scraper repairs, is written with AI.
          Automated tests run on every code change.
        </li>
        <li>
          <strong>Reading employers' letters.</strong> Some states publish little besides the
          letter. A language model on our own hardware reads the worker count, dates and job titles,
          and must quote the passage for each. Code drops any value whose quote is not in the
          letter, and what a state published is never overwritten. On{" "}
          <Src path="docs/ml/letter-facts.md">100 letters held back for testing</Src>, 53 of the 56
          worker counts that passed our rules were right.
        </li>
        <li>
          <strong>Matching company names.</strong> A model suggests which differently spelled
          employers are the same. On{" "}
          <Src path="docs/ml/entity-resolution-model-card.md">a test set</Src> of pairs our usual
          matching can't resolve, it found 39 of 57 true matches and made 4 wrong ones. So it only
          suggests: no merge happens until the suggestion is accepted in a review queue, and a
          merge can be undone.
        </li>
        <li>
          <strong>Looking up employers.</strong> When other sources have no website for an
          employer, a language model <Src path="warn_v2/enrichment/agent.py">searches the web</Src> for it
          and gives a confidence score. It also searches for missing logos. We have not measured how
          often these are right.
        </li>
        <li>
          <strong>Filtering news.</strong> A language model removes headlines that are about
          something else. On{" "}
          <Src path="warn_v2/news/vet.py">331 labeled headlines</Src>, it kept 249 of 253
          good ones and caught 59 of 78 wrong ones, so some wrong ones still get through.
        </li>
        <li>
          <strong>Answering questions.</strong> On the <a href="/ask">Ask page</a>, a language
          model looks things up in our data. Code removes any link that our data didn't supply, and an answer
          left without a source is not shown. In{" "}
          <Src path="docs/evals/ask.md">our test of 100 questions</Src>, 96 answers were right. We
          wrote the questions ourselves.
        </li>
        <li>
          <strong>Writing the weekly reports.</strong> A language model writes the text from figures
          we computed. <Src path=".claude/skills/layoff-sentiment/validate.py">A script</Src> rejects
          a report containing a number or date that isn't in those figures.
        </li>
      </ul>

      <h2 id="failures">What went wrong, and what changed</h2>
      <ul>
        <li>
          <strong>Scrapers that succeeded on old files.</strong> In October 2026 we found that
          California, Illinois and Oregon had been{" "}
          <Src path=".claude/commands/heal-scraper.md">stuck for three to four months</Src>, and
          in December six states for three to eight weeks. That led to the{" "}
          <Src path="pull/539">silence and drift checks</Src>.
        </li>
        <li>
          <strong>An alarm that cried wolf.</strong> At first, two quiet days in California set off
          the silence check, because the state posts only about twice a week. The check now{" "}
          <Src path="warn_v2/observability/freshness.py">allows for that</Src>.
        </li>
        <li>
          <strong>The same layoff counted many times.</strong> Until December 2026 our totals
          included letters that restated an earlier one.{" "}
          <Src path="pull/552">Counting each layoff's workers once</Src> took the all-time total
          from 10.66 million to 10.47 million (on January 2, 2027).
        </li>
      </ul>

      <p>
        Found another one? <a href={`${REPO}/issues`}>Open an issue</a> or write to{" "}
        <a href="mailto:info@warnindex.com">info@warnindex.com</a>.
      </p>
    </ContentPage>
  );
}
