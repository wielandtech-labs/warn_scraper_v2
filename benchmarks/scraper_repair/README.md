# Scraper repair benchmark

Can a model repair a scraper that broke in production? Each task is a real break
from this repository's history: the code as it was the day before the fix, the
file the state had published, and a short report of the symptom. The model gets a
shell and has to find the cause and fix it.

## Results

One attempt per task at medium effort, run on 2027-01-01:

| | Claude Opus 5.6 | Claude Haiku 5.5 |
|---|---|---|
| **Resolved** | **26 of 26** | **24 of 26** |
| Resolved before four checks were corrected | 23 of 26 | 21 of 26 |
| Breaks we fixed by 2026-10-31 | 15 of 15 | 15 of 15 |
| Breaks we fixed after 2026-10-31 | 11 of 11 | 9 of 11 |
| Cost of all 26 | $11.94 | $0.24 |
| Median time per task | 4.0 min | 3.4 min |

Haiku's two misses:

- `nm-moved-pdf`: when the state's page is down, its fix goes back to the
  out-of-date file without saying so.
- `il-supplemental-rows`: it dates a supplemental notice by the original filing
  instead of the day the supplement arrived.

Read these numbers with care:

- **One attempt each.** A rerun could move either score by a task or more.
- **Four checks were corrected after we saw the results**, because they failed
  correct fixes (see [Limits](#limits)). The same attempts were then graded
  again, which added three tasks to each model's score.
- **Some fixes may have been in the training data.** They are public, and Opus
  5.6's knowledge runs to October 2026. The later breaks are the fairer test.
- We read the scraper code in all 52 patches and found no hard-coded answers and
  no tampering with the tests.

## Tasks

| Task | State | What broke | Fixed on |
|---|---|---|---|
| `oh-csv-source` | OH | The state swapped its web table for a CSV file | 2026-06-26 |
| `co-yearly-sheets` | CO | Each year has its own spreadsheet; only 2021's is read | 2026-07-02 |
| `la-2025-layout` | LA | The PDF table lost its header and put name and address in one cell | 2026-07-02 |
| `ri-truncated-workbook` | RI | The workbook is cut off at the end | 2026-07-02 |
| `ms-stacked-headers` | MS | PDF table headers are split over several rows | 2026-07-07 |
| `ny-split-labels` | NY | On some old pages the field labels are split over two lines | 2026-07-07 |
| `ut-year-tables` | UT | Only the first of several yearly tables is read | 2026-07-10 |
| `ca-renamed-report` | CA | The report was renamed; the old address still serves last year's | 2026-10-07 |
| `mn-monthly-reports` | MN | The monthly PDFs stopped; notices are now listed on a web page | 2026-10-07 |
| `ms-ghost-columns` | MS | A PDF table row whose company name sits in the wrong column is dropped | 2026-10-07 |
| `ms-non-warn-tags` | MS | Voluntary (non-WARN) notices aren't marked as such | 2026-10-07 |
| `or-missing-notices` | OR | Notices with no county are never seen | 2026-10-07 |
| `pa-schedule-lines` | PA | Schedule lines are read as new employers | 2026-10-18 |
| `nc-closure-type` | NC | Closure or layoff is read from the wrong column | 2026-10-31 |
| `wa-closure-type` | WA | Closure or layoff is read from the wrong column | 2026-10-31 |
| `ia-reuploaded-log` | IA | The workbook was uploaded again under a new number; the old address is gone | 2026-11-07 |
| `ny-street-words` | NY | Part of the street ends up in the city | 2026-11-09 |
| `ny-crosstab-export` | NY | The CSV is now UTF-16 and tab-separated | 2026-12-01 |
| `il-skipped-month` | IL | The newest report is skipped because of how its file is named | 2026-12-12 |
| `il-supplemental-rows` | IL | A second table with other columns is read as part of the first | 2026-12-12 |
| `ky-newest-csv` | KY | File names changed style, so sorting them no longer finds the newest | 2026-12-12 |
| `mi-dropped-cards` | MI | A date field was renamed, so new notices are dropped | 2026-12-12 |
| `nm-moved-pdf` | NM | The PDF moved; the old address still serves an out-of-date copy | 2026-12-12 |
| `ri-moved-workbook` | RI | The workbook moved; the old address still serves an out-of-date copy | 2026-12-12 |
| `wi-frozen-sheet` | WI | The spreadsheet behind the page is no longer updated | 2026-12-12 |
| `ms-outage-page` | MS | An outage page is taken for the report | 2026-12-20 |

The report never says what broke, only what the repair job would have seen: an
error, a data check that looks wrong, or a state that has gone quiet. In the
quiet ones every run succeeds, so there is no error message to start from.

## Run it

Needs Docker, [uv](https://docs.astral.sh/uv/) and a full clone: tasks are built
from git history, so a shallow clone won't do.

```bash
uv sync --extra dev
uv run python -m benchmarks.scraper_repair.bench build
uv run python -m benchmarks.scraper_repair.bench validate --jobs 10   # free, two to three minutes
```

`validate` proves each task is sound: the broken code fails every hidden test,
our own fix passes them all, and the regression tests pass on both. Each job is a
sandbox with 2 CPUs; the default is 5 at once.

Try one by hand, or with any other agent:

```bash
uv run python -m benchmarks.scraper_repair.bench prepare ut-year-tables /tmp/ut
# edit /tmp/ut/warn_v2/scrapers/states/ut.py
uv run python -m benchmarks.scraper_repair.bench grade ut-year-tables /tmp/ut
```

Run a model. **This costs money**; `--max-usd` is required and is checked before
every request, so a batch can go over by at most one request:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
uv run python -m benchmarks.scraper_repair.bench run --model claude-opus-5-6 --runs 3 --max-usd 20
```

Each attempt saves its transcript, patch, tokens, cost, time and grade under
`runs/`, which git ignores.

## How a fix is graded

A fix counts as **resolved** when both hold:

- **Hidden tests** all pass. They call the scraper's public `parse()` and
  `fetch()`, or a function that the broken code already had and the report names.
  They never call a helper that our fix happened to add, so any correct fix can
  pass. They check only what follows from the report, the saved files and the
  rules every task shares (`SYSTEM` in `agent.py`). Where it can be done, one test
  uses names, dates or addresses the model never saw, so hard-coding the sample
  fails.
- **Regression tests** all still pass: every state's parser tests as they were
  that day. Tests that our own fix also made obsolete are listed in `task.json`
  under `regression_exclude`.

Only Python code under `warn_v2/` is taken from the attempt. It is laid over a
clean copy of the broken code, so edits to tests or saved samples change nothing.

## What the model can and can't see

Commands run in a container with no network, no git history, no project docs and
no hidden tests. Its clock is set to the day of the break. Calls to the model are
made from outside the container.

## Limits

- **The real fixes are public.** A model trained after a fix was merged may have
  seen it. Compare a task's "Fixed on" date with the model's training cutoff, and
  report tasks on each side separately.
- The sample is small, and all from one codebase. Report the number of runs with
  any score.
- Tasks built on a PDF, and a few others, have no altered copy, so hard-coding
  would have to be caught by reading the patch.
- An attempt's code runs in the same process as the tests that grade it. Nothing
  stops a fix from tampering with them, so read the patches before publishing.
- Four checks were loosened after the first full run, because they failed correct
  fixes: `co-yearly-sheets` wanted past years that the report never asked for,
  `la-2025-layout` refused a notice without a date, `mn-monthly-reports` wanted a
  link in one of two valid fields, and `ms-ghost-columns` ran an old test that
  asserts another bug. Scores before and after that change aren't comparable.
- Most saved files are the state's own. Where a state's file wasn't kept, a
  stand-in in the same layout takes its place, and the task's report says so.
  Figures in a report come from running the broken code on the saved files, so
  they can differ from what was seen on the day.
- Where the break is in the download, `responses.json` lists every saved address,
  the right one among them. Finding it is easier than on the live site.
- No browser download is covered: in `mn-monthly-reports`, `ny-crosstab-export`
  and `oh-csv-source` only `parse()` is checked.
