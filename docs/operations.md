# Operations

How WARN Index runs in production, plus local-development notes. Moved out of
the README; the deployment notes are dated and some details have since
changed (the Helm chart's `values.yaml` and the prod HelmRelease in
`wielandtech-labs/w_homelab` are the source of truth for schedules and sizes).

## Build phases

- [x] Phase 0 — scaffold + first state (CA)
- [x] Phase 1 — 5 representative states (CA, TX, NY, FL, WA)
- [x] Phase 2 — replayable failure snapshots + repair workflow (the original in-app self-heal agent was retired 2026-06-19 in favor of the Claude Code `/heal-scraper` op)
- [x] Phase 3 — bulk-port remaining states (46 jurisdictions)
- [x] **Production deployment live** (K3s via Flux, CloudNativePG, 2026-05-26)
- [x] Phase 4 — enrichment agent (Claude + web search, runs every 6 h)
- [x] Phase 5 — API + Grafana + AlertManager
- [x] Phase 6 — React SPA (dashboard, notices, companies, map, stats)

## Production deployment (as of 2026-05-26)

The scraper runs in a K3s homelab cluster managed by Flux GitOps (see
`w_homelab` repo at `wielandtech-labs/w_homelab`).

**Verifying an image:** every image pushed from `main` gets a signed build
provenance and a signed SBOM (CycloneDX), made by `docker.yml` with GitHub's
keyless signing. Images built before this was added have neither. Check one
with a logged-in [`gh`](https://cli.github.com):

```bash
IMAGE=oci://ghcr.io/wielandtech-labs/warn-v2:latest   # or any newer tag
WORKFLOW=wielandtech-labs/warn_scraper_v2/.github/workflows/docker.yml

# Built by our workflow, from main
gh attestation verify "$IMAGE" --repo wielandtech-labs/warn_scraper_v2 \
  --signer-workflow "$WORKFLOW" --source-ref refs/heads/main

# Same check for the SBOM, saving it to sbom.json
gh attestation verify "$IMAGE" --repo wielandtech-labs/warn_scraper_v2 \
  --signer-workflow "$WORKFLOW" --source-ref refs/heads/main \
  --predicate-type https://cyclonedx.org/bom \
  --format json --jq '.[0].verificationResult.statement.predicate' > sbom.json
```

The signature lands a few minutes after the tag. If another merge cancels the
run in that time, the older tag stays unsigned; the newest one is always signed
once its run is green. Nothing in the cluster checks signatures before
deploying. The same workflow run scans the image with Trivy and reports fixable
critical and high findings in the repo's Security tab.

**Infrastructure stack:**
- **Image**: `ghcr.io/wielandtech-labs/warn-v2` — built by `.github/workflows/docker.yml`,
  tagged `YYYYMMDD-HHMMSS-{sha}` for Flux Image Automation auto-upgrades
- **GitOps source**: `GitRepository` → `HelmRelease` using `charts/warn-v2`
  from this repo directly (not an OCI/HelmRepository)
- **Database**: shared CloudNativePG `postgres-cluster` in the `database` namespace;
  app uses `postgres-cluster-rw.database.svc.cluster.local:5432/warn_v2`
- **Alembic**: initial migration (`revision a1b2c3d4e5f6`) ran 2026-05-26;
  all four tables live (`locations`, `companies`, `notices`, `scraper_runs`)
- **CronJobs**: `warn-v2-warn-v2-scraper` runs daily at 07:17 (`scrape-all`); `warn-v2-warn-v2-enricher` runs every 6 h at `:23` (`enrich`, 50 companies/run, 30 s between companies); `warn-v2-warn-v2-cross-check` (opt-in via `crossCheck.enabled`) runs daily at 09:17 (`cross-check`), re-fetching each state's live WARN page and recording drift vs. stored notices to `cross_check_runs`; `warn-v2-warn-v2-sentiment-report` runs weekly Mon 02:07 (`sentiment-report`, see [Sentiment reports](analytics.md#sentiment-reports--industry-scorecards)); `warn-v2-warn-v2-bls` (opt-in via `bls.enabled`) runs weekly Wed 12:40 (`fetch-bls`, see [Economic indicators](analytics.md#economic-indicators))
- **Snapshots PVC**: `synostorage-iscsi-retain`, 10 Gi, mounted at `/var/snapshots`

**Secrets in `warn-v2` namespace** (all SealedSecrets, reconciled by Flux):

| Secret | Key | Env var |
|--------|-----|---------|
| `warn-v2-db` | `url` | `DATABASE_URL` |
| `warn-v2-anthropic` | `api-key` | `ANTHROPIC_API_KEY` (enrichment) |
| `warn-v2-ask` | `claude-api-key`, `deepseek-api-key` | `ASK_CLAUDE_API_KEY`, `ASK_DEEPSEEK_API_KEY` (only the chosen provider's) |

> **Password rule**: `DATABASE_URL` must contain only URL-safe characters.
> Use `openssl rand -hex 20` to generate the Postgres role password — never
> a random generator that can produce `@`, `/`, `+`, or `=` in output.
> On the k3s cluster, use `~/.local/bin/kubeseal` (v0.37.0, installed 2026-05-26).

**Known issues as of 2026-05-27:**

- **GA**: `tcsg.edu/warn-public-view/` page sometimes doesn't settle to networkidle
  in under 60 s; scraper now uses `wait_until="load"` + `wait_for_selector("table")`.
- **MA**: mass.gov CSV endpoints reject plain httpx (403); scraper now downloads
  CSVs via the Playwright browser context so session cookies are shared.
- **TN** *(resolved 2026-06-26, PR #88)*: `tn.gov`'s WAF resets TLS connections
  for non-browser fingerprints; scraper now fetches via `curl_cffi`
  (`impersonate="chrome"`) with a short retry loop (the WAF still RSTs ~1 in 4
  handshakes). No proxy needed.

**Running a one-off migration or scrape on the cluster:**

```bash
# Alembic upgrade (run from a shell with kubectl access)
kubectl run alembic-init -n warn-v2 \
  --image=ghcr.io/wielandtech-labs/warn-v2:LATEST_TAG \
  --restart=Never \
  --overrides='{
    "spec":{"containers":[{
      "name":"alembic-init",
      "image":"ghcr.io/wielandtech-labs/warn-v2:LATEST_TAG",
      "command":["uv","run","alembic","upgrade","head"],
      "env":[{"name":"DATABASE_URL","valueFrom":{"secretKeyRef":{"name":"warn-v2-db","key":"url"}}}]
    }]}
  }'

# Manual scrape for one state
kubectl create job --from=cronjob/warn-v2-warn-v2-scraper manual-$(date +%s) -n warn-v2

# Or targeted:
kubectl run scrape-tx -n warn-v2 \
  --image=ghcr.io/wielandtech-labs/warn-v2:LATEST_TAG \
  --restart=Never \
  --overrides='{
    "spec":{"containers":[{
      "name":"scrape-tx",
      "image":"ghcr.io/wielandtech-labs/warn-v2:LATEST_TAG",
      "command":["uv","run","warn-v2","scrape-all","--states","TX"],
      "env":[
        {"name":"DATABASE_URL","valueFrom":{"secretKeyRef":{"name":"warn-v2-db","key":"url"}}},
        {"name":"ANTHROPIC_API_KEY","valueFrom":{"secretKeyRef":{"name":"warn-v2-anthropic","key":"api-key"}}},
        {"name":"SNAPSHOT_DIR","value":"/tmp"}
      ]
    }]}
  }'
```

## Questions answered by a language model (`/api/ask`)

Off while the chart's `ask.provider` is empty. The code is `warn_v2/ask/`.

**What it costs.** Every request books the most it can cost in `ask_budget` before it is
sent, and `ask.dailyUsd` (default $2, per UTC day) is never passed: past it the API
answers 503 until midnight UTC. `ask_questions` has a row per question with its tokens and
cost, never its text or who asked:

```sql
SELECT asked_at::date AS day, model, count(*), round(sum(microusd) / 1e6, 2) AS usd
FROM ask_questions GROUP BY 1, 2 ORDER BY 1 DESC;
```

The costs are our count at list prices (`warn_v2/ask/provider.py`), so compare them with
the provider's own bill now and then. In Prometheus: `warn_ask_spent_today_usd`,
`warn_ask_cost_usd_total`, `warn_ask_tokens_total`, `warn_ask_results_total`. The chart's
alerts fire at 80% of the limit, at the limit, when the provider refuses our key or is out of
credit, and when many questions fail.

The key is not the enricher's: its use shows up separately, it can be revoked alone, and a
spending limit on its workspace in the Claude Console is a second stop outside our code.

**Switching to DeepSeek.**

1. Name DeepSeek in the privacy policy (`privacy.tsx`) and on the page (`ask.tsx`), which
   both say Anthropic. Visitors' questions go to it, its privacy policy
   stores data in China, and its API terms (29 April 2026) say nothing on training or how long
   it keeps questions, but do oblige us to tell visitors.
2. Put its key into `warn-v2-ask` as `deepseek-api-key` (w_homelab,
   `generate-sealed-secrets.sh`).
3. Run the evaluation on it: a cheaper model can be wrong more often.
4. Set `ask.provider: deepseek` in the HelmRelease. Switching back is the same change.

## Traces

With `tracing.endpoint` set (chart), the API and every job send OpenTelemetry traces there; empty,
nothing is recorded. The code is `warn_v2/observability/tracing.py`. Services: `warn-v2-api`, which
keeps one request in ten (`tracing.apiSampleRatio`), and `warn-v2-job`, which keeps every run.

| To follow | Look for |
|---|---|
| A request | its route, e.g. `GET /api/notices/{notice_id}`, with its SQL below |
| A scrape | `scrape CA`, below `job scrape-all`: fetch, parse, validate, store |
| A model call | the spans with `gen_ai.request.model`: tokens, cost in USD, outcome |

**No letter text, question or search text is ever in a trace**: SQL without its parameters, the
route instead of the address, the class of an error instead of its message. Keep it that way when
adding a span: pass names and numbers.

## Coverage

48 jurisdictions implemented (47 states + DC):

| Implemented | Deferred |
|-------------|---------|
| AK, AL, AZ, CA, CO, CT, DC, DE, FL, GA, HI, IA, ID, IL, IN, KS, KY, LA, MA, MD, ME, MI, MN, MO, MS, MT, NC, ND, NE, NJ, NM, NV, NY, OH, OK, OR, PA, RI, SC, SD, TN, TX, UT, VA, VT, WA, WI, WV | AR, NH, WY (no public data) |

See [`docs/deferred-states.md`](deferred-states.md) for investigation notes on each deferred state, and [`docs/ROADMAP.md`](ROADMAP.md) for the agent-executable work tracks (healing, backfills, records requests, enrichment).

## Local testing under Windows Smart App Control

Smart App Control (SAC) on Windows blocks unsigned native extensions; some
wheels (numpy, pandas) ship `.pyd` binaries that SAC rejects, so the pandas-
touching tests fail locally with an "Application Control policy has blocked
this file" `ImportError`. The non-pandas tests (`tests/test_dedup.py`,
`tests/test_validate.py`, `tests/test_storage.py`) all run fine locally.

The full suite runs in GitHub Actions (Linux), which is the canonical
verification environment since production runs in K3s containers anyway. To
run the full suite locally either turn SAC off (one-way; not recommended),
install WSL2 (`wsl --install`), or build and `docker run` the image.
