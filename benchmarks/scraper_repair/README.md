# Scraper repair benchmark

Can a model repair a scraper that broke in production? Each task is a real break
from this repository's history: the code as it was the day before the fix, the
file the state had published, and a short report of the symptom. The model gets a
shell and has to find the cause and fix it.

**Status: five pilot tasks, no model results yet.**

| Task | State | What broke | Fixed on |
|---|---|---|---|
| `ms-ghost-columns` | MS | A PDF table row whose company name sits in the wrong column is dropped | 2026-10-07 |
| `ut-year-tables` | UT | Only the first of several yearly tables is read | 2026-07-10 |
| `oh-csv-source` | OH | The state swapped its web table for a CSV file | 2026-06-26 |
| `nm-moved-pdf` | NM | The PDF moved; the old address still serves an out-of-date copy | 2026-12-12 |
| `il-skipped-month` | IL | The newest report is skipped because of how its file is named | 2026-12-12 |

In the last two the scraper reports success and is wrong, so there is no error
message to start from.

## Run it

Needs Docker, [uv](https://docs.astral.sh/uv/) and a full clone: tasks are built
from git history, so a shallow clone won't do.

```bash
uv sync --extra dev
uv run python -m benchmarks.scraper_repair.bench build
uv run python -m benchmarks.scraper_repair.bench validate   # free, under a minute
```

`validate` proves each task is sound: the broken code fails every hidden test,
our own fix passes them all, and the regression tests pass on both.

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

- **Hidden tests** all pass. They call only the scraper's public `parse()` and
  `fetch()`, never a helper that our fix happened to add, so any correct fix can
  pass. Where the file is text, one test uses values the model never saw, so
  hard-coding the sample fails.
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
- The Mississippi report is a PDF with no altered copy, so hard-coding would
  have to be caught by reading the patch.
- An attempt's code runs in the same process as the tests that grade it. Nothing
  stops a fix from tampering with them, so read the patches before publishing.
- New Mexico's landing page is trimmed to its links. In the Illinois task an
  older report stands in for October's.
