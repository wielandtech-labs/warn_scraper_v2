# CLAUDE.md

## Repo overview

`warn_scraper_v2` — WARN Act layoff-notice scraper. 48 jurisdictions live.
K3s deployment via Flux + Helm chart in `charts/warn-v2/`.

## Helm chart version (`charts/warn-v2/Chart.yaml`)

**Only bump `version:` when the chart itself changes**, i.e. when you modify
anything under `charts/warn-v2/` (templates, `values.yaml`, `Chart.yaml`).

Do **not** bump for application-code-only changes (`warn_v2/`, `tests/`, etc.).
Those deploy via the image tag path:

```
PR merges → CI builds new image → new tag pushed to GHCR
→ Flux ImageUpdateAutomation detects new tag
→ pushes to flux/image-updates/prod branch
→ auto-merge GHA workflow merges to main
→ Flux sees updated values.image.tag → Helm upgrade → new pods
```

The HelmRelease uses a **GitRepository source** (not a chart museum), so Flux
reconciles on image-tag value changes — a chart version bump is not needed to
trigger deployment of new application code.

**Bump chart version when:** templates change, new values keys added, chart
dependencies change, or chart metadata changes.

**Do not bump when:** only `warn_v2/`, `tests/`, scripts, or docs change.

**Version collisions silently drop template changes.** Flux packages the chart
with `reconcileStrategy: ChartVersion`: if `version:` doesn't change, the chart
is NOT repackaged and your template edits never deploy — Helm keeps rendering
the old template with the new values (seen 2026-07-02: two PRs both targeted
0.1.21; a rebase deduped the identical bump, and the second PR's new CronJob
arg never rendered despite `Ready=True` everywhere). **Before merging a chart
PR, re-check that its `version:` is strictly greater than current `main`'s** —
if another chart PR merged first, bump again on top.
CI enforces this on pull requests (`chart-version` job,
`.github/scripts/check_chart_version.sh`), but each run compares against the
base the PR was last merged onto: a PR that was green before another chart PR
merged stays green until its next push. Re-check by hand, or push, before
merging.

**Editing a list in a pod spec can delete more than you removed.** Prod's
release is upgraded with a strategic-merge patch, which matches list entries
by a merge key (`containerPort` for `ports`). On 2026-10-13, #357 dropped one
of two `ports` entries that shared `containerPort: 8000`; the patch deleted
both, the probes and the Service targeted the port by name, and warnindex.com
returned 503 until #358. Since then the probes and Service target `8000` by
number, and the API declares `RollingUpdate` with `maxUnavailable: 0`, so a
spec that never becomes ready stalls the rollout instead of killing the only
pod. Patch outcomes are hard to predict: #358's upgrade did not put the deleted
port back (live `ports` stayed `[]`), and #360's did. After any change to `api-deployment.yaml`, check the **live** object, not just
`helm template`: `kubectl get deploy -n warn-v2 warn-v2-warn-v2-api -o yaml`.

## Cluster access

- `kubectl` / `flux` run natively on the Ubuntu workstation. The default context is
  read-only (global CLAUDE.md); prefer the `homelab-ro` MCP tools for reads.
- Credentials: always passed via `secretKeyRef` in pod specs — never decoded in transcript.
- `DATABASE_URL` secret: name `warn-v2-db`, key `url`.
- One-off Jobs: use `command: ["/app/.venv/bin/python","-c"]` for inline python
  (the system `python` lacks deps; the venv is also first on `PATH` in images
  built since #477, and `uv run python` still works); use
  `args: ["subcommand"]` for CLI entrypoints. Always clean up Jobs after.

## GitOps rules (mirrors w_homelab CLAUDE.md)

Make infrastructure changes in the repo, commit, and push. Do not apply
manifests directly to the cluster unless the user explicitly asks for a
break-glass operation.

## Ruff

Ruff is pinned exactly in `pyproject.toml` (dev extras) so lint results don't
drift when a new ruff release ships new rules. To upgrade: bump the pin, run
`uv lock`, and fix any new findings in the **same PR** (CI runs
`ruff check .` repo-wide, so new rules surface in files the PR doesn't
otherwise touch).

## Test suite

Run with: `.venv/bin/python -m pytest` from the main checkout root
(`uv` is on PATH too; `uv sync` refreshes the venv). All 1900+ tests should
pass with 0 failures before opening a PR.

Tests marked `slow` (the ML model-training tests) take ~2/3 of the runtime.
For a quick loop use `-m "not slow" -n 4` (pytest-xdist); run the full suite
before a PR. CI runs the two halves as parallel jobs, `test` and `test-slow`.
Both count: there is no branch protection, so a red `test-slow` won't block a
merge on its own. Mark a new test `slow` if it takes more than ~1s locally.
With `-n`, set `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1`: each worker otherwise
starts a maths thread per core, and on the 32-core workstation both suites took
over 9 minutes instead of 1 (2026-12-29).

Cap BLAS/OpenMP threads when running xdist on the workstation: each worker's
ML tests otherwise spawn a thread per core. On 2026-12-01, `-n 8` with
uncapped threads (8 workers × ~8 threads, load average 63, on a box that is
also a k3s node) stalled at ~92% for 30 minutes. The same suite with
`OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 ... -n 4` took
52 s. If a run hangs, killing pytest orphans its xdist workers, so check for
leftover `python -u -c import sys;exec(...)` processes.

**Every production fix ships with a test that fails without it.** Check it:
undo the source change, run the test, see it fail. Name the PR or commit in the
test's docstring. `tests/test_chart.py` (needs `helm`) covers rendered
manifests, `tests/test_migrations_postgres.py` (needs `TEST_POSTGRES_URL`)
covers model/migration drift, and `tests/test_browser.py` (setup in its
docstring) covers the website in Chromium; they skip locally without those, and
CI fails if they skip there. The browser tests read `frontend/dist`: rebuild it
after every frontend change, or they test the old site. Purely visual changes
(spacing, wording) need no test.

From a git worktree (which has no `.venv` of its own): run
`~/workspace/warn_scraper_v2/.venv/bin/python -m pytest`
with the worktree as cwd — `-m` puts the cwd first on `sys.path`, so the
worktree's `warn_v2` shadows the venv's editable install and the worktree code
is what actually gets tested (verify once with
`python -c "import warn_v2; print(warn_v2.__file__)"`).

Same trap for one-off scripts: `python some_script.py` puts the *script's*
directory first on `sys.path`, so `warn_v2` silently resolves to the venv's
editable install of the main checkout — old code, no error. This isn't only a
worktree concern: `warn_scrapper_v2` (double-p) was a **stale second checkout
of this same repository** on the old Windows workstation. Its remote read
`wielandtech/warn_scraper_v2`, which looks like a separate personal-account
repo but is just GitHub's post-transfer redirect to
`wielandtech-labs/warn_scraper_v2` — same repository id, one repo. Nothing
fetches that checkout, so it drifts: seen 2026-07-21, 11 days / dozens of
commits stale, which silently reproduced a phantom MA parser "break" already
fixed on main. Never run a script as
`python path/to/script.py` against the sibling venv; use
`python -c "..."` (cwd is `sys.path[0]` for `-c`) or `python -m` with this
repo as cwd, and verify once with
`python -c "import warn_v2; print(warn_v2.__file__)"` before trusting results.

## Database migrations (Alembic)

Create migrations **only** with `uv run alembic revision [--autogenerate] -m "..."`.
Never hand-author a migration file, and never pick the revision id or a
sequential number yourself — Alembic generates a random id + a
`YYYYMMDD_<rev>_<slug>.py` filename. Hand-incrementing the old `0014`/hex pattern
is what produced duplicate revision ids → a dual Alembic head that broke a prod
deploy. CI (`Alembic single head` step) fails on >1 head; resolve parallel heads
with `uv run alembic merge heads -m "..."`. Postgres-only DDL must be guarded
with a dialect check (tests use SQLite via `create_all`). See
`warn_v2/db/migrations/README`.

Autogenerate needs a live DB at head to diff against, and `alembic upgrade head`
does NOT run on SQLite (an old migration has an unguarded `ALTER COLUMN ... TYPE`).
Workaround for a new-table migration without touching prod: point DATABASE_URL at
a scratch SQLite file, `Base.metadata.create_all(engine)` then `drop()` the new
model's table, `alembic stamp head`, then `alembic revision --autogenerate` —
the diff contains exactly the new table.

## A "Running" enricher pod may be dead

The enricher drives a headless browser, so it can fail without its process
exiting. If a pod shows `Running` with no new log lines, don't wait on it —
`concurrencyPolicy: Forbid` means every later run is being suppressed while you
do. Diagnose from inside the pod (all read-only):

```
kubectl -n warn-v2 exec <pod> -- sh -c 'cat /proc/1/wchan; cat /sys/fs/cgroup/memory.events'
```

`wchan=ep_poll` with ~0 CPU means the Playwright client is blocked on its driver
pipe. Then check `memory.events`: **`oom_kill` counts processes, not pods.**
With `oom_group_kill 0` the kernel killed one process inside the cgroup — for
this workload that is the Chromium renderer, which leaves PID 1 alive and
waiting forever. `memory.peak` equal to the limit confirms it. So the *same*
root cause shows up either as an `OOMKilled` pod (kernel picked PID 1, and the
SIGKILL leaves the provider seat lock held, so the `backoffLimit: 1` retry fails
on a stale lock) or as a pod that hangs for days (kernel picked the renderer).
Per-run memory history:

```
max_over_time(container_memory_working_set_bytes{namespace="warn-v2",container="enricher"}[2h])
```

Both shapes are now bounded — a per-lookup SIGALRM watchdog in
`warn_v2/enrichment/worker.py` and `enricher.activeDeadlineSeconds` in the
chart — but a wedge that outlives both is still diagnosed this way.

## The enricher runs a DIFFERENT image

The `enricher` CronJob does **not** run the app image. It runs a private derived
image, built `FROM ghcr.io/wielandtech-labs/warn-v2:${BASE_TAG:-latest}` in a
separate private repo that adds the commercial provider tier. Ask for the repo
name if you need it — it is deliberately not written down here, and CI reaches it
through the `PROVIDER_DISPATCH_REPO` secret.

**Merging a warn_v2 change to main does not deploy it to the enricher.** It only
republishes `warn-v2:latest`; nothing rebuilds the provider image until something
is pushed to *its* main, so the enricher keeps running whatever warn_v2 snapshot
its image was built from — on 2026-09-08 that was a 2026-07-10 snapshot, two
months stale.

To ship an enrichment change: merge the warn_v2 PR, **wait** for its
`docker.yml` to publish `latest` (the provider build reads `latest` at build
time, so merging out of order rebuilds on the stale base), then merge in the
provider repo — its `docker.yml` rebuilds on any push to main, and a Flux
ImagePolicy bumps the HelmRelease from there.

**A failed provider build was silent, and the chart keeps moving.** warn_v2's
`docker.yml` dispatches a provider rebuild on every merge that builds an image.
Until #481 nothing reported whether that build succeeded; now the
`Provider image rebuild` job (`.github/scripts/wait_for_provider_build.sh`)
waits for it and turns the run on main red if it fails, never starts, or does
not finish in time. A red run is the only alert, so look at it. Either way,
prod keeps the last good provider image while chart changes still apply to it. On 2026-10-16, #382 made the base non-root (`USER warn`,
browsers at `/ms-playwright`). Every provider build after it failed (its root-owned
`COPY` broke `uv pip install` under `USER warn`). The chart's new `runAsUser: 1000`
then ran the old root-base image, Playwright looked for browsers in
`/.cache/ms-playwright`, and the enricher enriched 0 for two days. After any
Dockerfile, user or securityContext change, check that the
`Provider image rebuild` job on the merge commit is green (or directly:
`gh run list -R <provider repo> -w docker.yml`). A docs-only merge builds no
image and dispatches nothing, so that job does not run for it.

## Production gate

Merging to main is a production deploy (the image-tag chain above runs
unattended). No dev/QA tier exists for this app — verify locally and run
`/code-review` before merging.

**Rollback.** Reverting the image tag in w_homelab is not enough on its own.
The tag lines in `clusters/prod/apps/warn-v2/` carry a Flux `$imagepolicy`
marker, and image automation sets a marked tag back to the newest one within
minutes, so a plain revert redeploys the bad image. (This is read from the
automation config; `wielandtech-labs/w_homelab#1614` tracks confirming it on
the cluster.) Two rollbacks hold:

- **Pin in w_homelab** (fastest, no build): a PR that sets the previous tag
  *and removes the marker* from that line. w_homelab's `rollback` skill does
  this and opens an issue to put the marker back. While a line is pinned, new
  merges here build images that prod ignores.
- **Roll forward here**: revert the bad commit and merge. CI builds a newer
  tag and the automation deploys it.

Three lines are marked, each on its own policy: the app image, `warn-ml`, and
the enricher's `providerImage`. Roll back only the one that broke. A pinned
image does not undo a chart change (the chart comes from this repo's `main`):
revert the chart commit here, with a new chart `version:`, or the revert never
deploys. If the bad release ran a migration, check that the older image still
runs against the new schema before going back to it.
