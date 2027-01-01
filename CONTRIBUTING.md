# Contributing to WARN Index

Fixes, new data sources and bug reports are welcome. For anything bigger than a
small fix, please open an
[issue](https://github.com/wielandtech-labs/warn_scraper_v2/issues) first so we
can agree on the approach. Wrong or missing data is worth an issue too: include
the state, the employer and a link to the state's own notice.

## Setup

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/). Node 24 is only
needed for the frontend, and Postgres only to run the app itself.

```bash
git clone https://github.com/<you>/warn_scraper_v2 && cd warn_scraper_v2
uv sync --extra dev                                # add --extra browser for Playwright
uv run python -m pytest -m "not slow" -n 4         # quick test run, uses SQLite
```

To scrape into a database, serve the site or work on the frontend, follow the
[quick start](README.md#quick-start).

## How a scraper works

Each state is one module, `warn_v2/scrapers/states/<xx>.py`, with two steps:

- `fetch()` downloads the source and returns raw bytes. It raises
  `ScrapeFailed` if the source can't be reached.
- `parse(raw)` turns those bytes into `NoticeRow`s. It does no network or
  database work, so a saved page can be replayed against a fixed parser. It
  raises `ParseFailed` if it can't read the bytes.

The class also sets `state`, `source_url`, `expected_row_range` and
`required_fields`. A run is rejected if the row count is outside the range, or
if a required field is blank in more than 10% of rows. The full contract is in
[`warn_v2/scrapers/base.py`](warn_v2/scrapers/base.py).

This runs one scraper against the live site, with no database:

```bash
uv run python - <<'PY'
from warn_v2.pipeline.validate import validate
from warn_v2.scrapers.registry import get_scraper

scraper = get_scraper("CA")
rows = scraper.parse(scraper.fetch())
print(validate(scraper, rows))
print(*rows[:3], sep="\n")
PY
```

Some scrapers log a "DATABASE_URL is not set" traceback here, because they look
for a cached copy first. You can ignore it.

## Repair a scraper

1. Run the snippet above. A network error usually means the site is down or
   blocking you, not that the parser is broken. A 404 on a site that is
   otherwise up means the file moved.
2. Compare the live page with what `parse()` expects and with the saved samples
   in `warn_v2/scrapers/fixtures/<xx>/`.
3. Fix `parse()` so it reads the live page **and** the existing samples. Old
   layouts are still needed for historical data. If you change a URL, check that
   the new file's latest notice isn't older than what the site already shows.
4. Add a trimmed sample of the new layout to the fixtures, and a test in
   `tests/test_<xx>.py` that fails without your fix.

With Claude Code, `/heal-scraper CA` does these steps; see
[Repairing a broken scraper](docs/repairing-scrapers.md).

## Add a state

Three states have no scraper (Arkansas, New Hampshire and Wyoming), because they
publish no usable list. Read [`docs/deferred-states.md`](docs/deferred-states.md)
before starting on one.

1. Create `warn_v2/scrapers/states/<xx>.py` and end it with
   `register(XXScraper())`. Modules in that folder are found automatically. Use
   `warn_v2/scrapers/states/al.py` as a model, or `de.py` if the state's site
   runs on JobLink.
2. Parse dates, numbers and text with the helpers in
   `warn_v2/scrapers/_helpers.py`. Prefer plain HTTP; use
   `warn_v2/scrapers/playwright_base.py` only if the page needs a real browser.
3. Save a sample of the source in `warn_v2/scrapers/fixtures/<xx>/` and test
   `parse()` on it in `tests/test_<xx>.py`. Tests must not use the network.
4. Update `docs/deferred-states.md` and the coverage numbers in `README.md`.

## Before you open a pull request

```bash
uv run ruff check --fix .
uv run mypy warn_v2
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1   # else each worker uses every core
uv run python -m pytest -n 4                       # the full suite, slow tests included
cd frontend && npm ci && npm run lint && npm run build   # if you changed the frontend
```

These checks must pass before a pull request can merge:

| Check | What it runs |
|-------|--------------|
| `test` | Ruff, mypy, a single Alembic head, and the quick tests |
| `test-slow` | The machine-learning tests |
| `test-postgres` | Migrations and upserts on real Postgres |
| `chart`, `chart-version` | The Helm chart; its `version` must go up if `charts/` changed |
| `frontend`, `browser` | Frontend lint and build, then the built site in Chromium |

CodeQL also scans each pull request for security problems. Please look at
anything it flags.

- Keep the change small and limited to one thing.
- Every bug fix needs a test that fails without it.
- Create database migrations with `uv run alembic revision -m "..."`, never by
  hand, so that revision ids don't collide.
- Title the pull request like `fix(scraper): repair CA parser` or
  `feat(api): ...`.
- Never commit secrets or a `.env` file.

Pull requests from forks run only on GitHub-hosted runners and don't build the
Docker image. A maintainer may need to approve your first run. Merging to `main`
deploys to [warnindex.com](https://warnindex.com), so a maintainer does that.

## License

Code contributions are licensed under [AGPL-3.0-or-later](LICENSE), like the
rest of the code.
