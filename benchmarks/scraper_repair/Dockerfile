# Sandbox for the scraper repair benchmark: the project's locked dependencies
# and nothing else. No project source, no git history. Build context = repo root.
FROM python:3.13-slim

# libfaketime pins each task's clock to the day of the break: some scrapers
# pick "this year's" file, so the same task would change with the calendar.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libfaketime ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s "$(find /usr/lib -name libfaketime.so.1)" /usr/local/lib/libfaketime.so.1

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /usr/local/bin/uv
WORKDIR /opt/bench
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --extra dev --no-install-project --no-cache

ENV PATH=/opt/bench/.venv/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp
WORKDIR /work
