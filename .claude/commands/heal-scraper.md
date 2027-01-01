---
description: Reproduce and fix a broken WARN state scraper, then open a PR
argument-hint: "[STATE...]  (e.g. CA, or CA TX NY; empty = check every state)"
---

# Repair broken WARN state scrapers

You are repairing WARN state scrapers that have broken because the upstream page
or file format changed. This op replaces the retired in-app self-heal agent: you
*are* the agent, with real tools and a human reviewing the PR.

**A state is "fixed" only when ALL of these hold** — treat this as the success
criterion and loop until it's actually met, not until the change "looks right":

1. The live source reproduces cleanly: `validate()` returns `ok=True` (row count
   within `expected_row_range`, all `required_fields` present in >90% of rows).
2. The state's golden-fixture test still passes (don't fix live by breaking the
   committed sample).
3. The full test suite is green.

Keep diffs **surgical** — touch only the broken parser. Match the surrounding
style. **Never merge** a PR: merging `main` is a production deploy.

## Setup (run once at the start)

```bash
# Work from the repo/worktree root. The scraper deps live in the main checkout's
# venv (project CLAUDE.md): use its python with the worktree as cwd so the
# worktree's warn_v2 shadows the venv's editable install.
PY="$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python"
# gh auth: gh's stored login, or GH_TOKEN where the task runner sets one.
```

## Targets

`$ARGUMENTS` — a list of state abbreviations to repair. If empty, check **every**
registered state:

```bash
"$PY" -c "from warn_v2.scrapers.registry import all_states; print(' '.join(all_states()))"
```

## Known-offline states (read once, before the per-state loop)

`scraper.offlineStates` in `charts/warn-v2/values.yaml` lists states whose source
is offline at the publisher's end, with the tracking issue in its comment. A
person already knows, so for these states a `FETCH_FAILED` or a **silent** flag
is **not** a target: still run step 1, but if it fails, report one line,
`known offline (<issue>)`, and move on. Don't diagnose it, and don't list it as
needing a person. If step 1 succeeds, open the source page: if it shows the
agency's live WARN listing again, report `back online, needs a person (remove
from offlineStates, see <issue>)`; if it's a stale copy or a placeholder, it's
still `known offline`. A **drift** flag still makes the state a target: the data may have come back under
new links that the scraper doesn't read yet.

## Staleness check (run once, before the per-state loop)

A scraper that reads the **wrong** source never fails. It reports `not_modified`
or `ok` with `rows_new=0`, and the step-1 repro passes because it re-reads the
same stale file. (Seen 2026-10-07: CA, IL and OR froze for 3-4 months this way;
2026-12-12: KY, RI, IL, NM, MI and WI for 3-8 weeks.) Prod computes two signals
per state (`warn_v2/observability/freshness.py`). Read them:

```bash
"$PY" - <<'PY'
import httpx
recs = httpx.get("https://warnindex.com/api/freshness", timeout=60).json()
for r in recs:
    if r["silent"]:
        print(f"{r['state']} SILENT p={r['p_silence']:.2g}: no new notice for "
              f"{r['age_days']}d (last landed {r['last_new_seen']}, newest "
              f"notice_date {r['newest_notice_date']}, {r['baseline_n']} in the prior year)")
    if r["drift"]:
        print(f"{r['state']} DRIFT: landing page changed {r['source_changed_at']} "
              f"(after the last new notice); final_url={r['source_final_url']} "
              f"added_links={r['added_links']}")
    if r["last_check_error"] and not (r["silent"] or r["drift"]):
        print(f"{r['state']} (landing-page check failing: {r['last_check_error']})")
print("flagged:", " ".join(r["state"] for r in recs if r["silent"] or r["drift"]) or "none")
PY
```

- **silent**: the state's last *new* notice (first-seen time: the newest
  `scraped_at` among notices dated within the past year) is so old that, at
  the state's usual rate (its notices in the year before its newest
  notice_date, capped at two postings a week because notices arrive in
  batches), the Poisson chance of that much quiet is under 1%. It uses
  first-seen time, not notice_date, because some states publish weeks late
  (NY's median lag is ~60 days), and so a backfill of old years can't make a
  state look alive. It catches high-volume states after ~16 quiet days; a ~5/yr state
  essentially never trips it.
- **drift**: after each nightly scrape, prod fetches every state's human
  landing page and records its final URL (after redirects) and its set of
  data-file links. Drift means that page changed **after** the state last
  gained a notice, more than 36h ago, so the scraper had its chance to pick
  the change up and didn't. This covers low-volume states too. Link sets also
  change for benign reasons (a new monthly file the scraper does read), so
  drift means "look", not "broken".

**Every flagged state is a target**, even if it isn't in `$ARGUMENTS` (except
known-offline ones that are only silent). In step 1, a flagged state's
`VALIDATE ok=True` does **not** mean "ok": the
scraper agreeing with itself proves nothing. For **drift**, start with
`added_links` and `final_url`: is the new link (a renamed current-year file, a
new fiscal/program-year or monthly report) or the moved page what the scraper
should now be reading? Then, for either signal, open the state's human-facing
landing page (the module docstring names it) and confirm there is nothing
newer than prod's newest date: a renamed current-year file, a new
fiscal/program-year link, notices outside the filter the scraper crawls. If
something newer exists, it's a real break (diagnose, fix, PR as below). If the
source is genuinely quiet (or its next quarterly/monthly file isn't out yet,
or the added link is one the scraper already reads), report `quiet (verified
<source>, newest <date>)` and move on. A `last_check_error` (e.g. a landing
page that rejects bots) usually only means drift can't be seen for that state;
silence still applies. **Exception:** `page has no data links (was N)` is also
what a page looks like after its data moved elsewhere ("notices are now at
…"). If that error persists, open the page and treat the state as a target.

## Per state `XX` (module `warn_v2/scrapers/states/<xx>.py`, fixtures `warn_v2/scrapers/fixtures/<xx>/`)

### 1. Reproduce the break live (no DB, no cluster)

```bash
"$PY" - <<'PY'
import sys, traceback
from warn_v2.scrapers.registry import get_scraper
from warn_v2.pipeline.validate import validate
state = "XX"
s = get_scraper(state)
try:
    raw = s.fetch()
except Exception as e:
    print(f"FETCH_FAILED: {type(e).__name__}: {e}")   # usually transient; see "Classify the result"
    sys.exit(0)
try:
    rows = s.parse(raw)
except Exception:
    # persist the failing bytes for replay while you iterate on parse()
    from warn_v2.pipeline.runner import _save_snapshot
    p = _save_snapshot(state, raw)
    print(f"PARSE_RAISED, snapshot={p}\n{traceback.format_exc()}")
    sys.exit(0)
r = validate(s, rows)
print(f"VALIDATE ok={r.ok} rows={r.row_count} expected={s.expected_row_range} reason={r.reason}")
if not r.ok:
    from warn_v2.pipeline.runner import _save_snapshot
    print("snapshot=", _save_snapshot(state, raw))
PY
```

**Classify the result:**
- `FETCH_FAILED` → the source is down or blocking; this is **not** a parser bug.
  If prod last succeeded within 3 days, report it as transient/skipped and move
  on. If not, it is **persistent**: see below. (If many states FETCH_FAIL at once,
  suspect the network, not the scrapers.) **Exception:** a 404/410 from a site
  that is otherwise up means the file moved, which is a real break. Continue to
  step 2. When repointing a URL, check that the new file's newest notice is not
  older than prod's: a look-alike can be a frozen copy (NV #303 did this).

  **Persistent fetch failure** (no prod success for more than 3 days, and not a
  known-offline state). Look up
  the last success before calling any `FETCH_FAILED` transient:

  ```bash
  curl -s https://warnindex.com/api/scraper-runs/status |
    jq -r '.[] | select(.state=="XX") | [.last_success_at, .last_status, .error] | @tsv'
  ```

  Find out why it fails (status code, `cf-mitigated` header, body, redirect
  target). If the page or file moved, it's a real break: continue to step 2. If
  the site is refusing us (403/401, a 202 or a "Just a moment..." challenge
  page), **don't** change `fetch()` to get past it: whether to do that is a
  person's decision (IA and MD use curl_cffi because one was made). Report
  `blocked since <last success>, needs a person (<evidence>)`. If it is simply
  down, report `down since <last success>, needs a person`. Repeat the line
  every run until it's resolved.
- `PARSE_RAISED` or `VALIDATE ok=False` → a **real break**. The snapshot path is
  printed; you'll replay against it. Continue.
- `VALIDATE ok=True` → nothing to fix. Report "ok" and move on, **unless** the
  staleness check flagged the state (see above).

### 2. Diagnose

Read `warn_v2/scrapers/states/<xx>.py` and the golden fixture under
`warn_v2/scrapers/fixtures/<xx>/`. Inspect the saved snapshot (it's the raw
bytes — HTML/CSV/XLSX/PDF). Diff what `parse()` expects against what the live
page now provides (renamed columns, moved table, changed selector, new header
row, encoding shift, etc.). Reuse the shared coercers in
`warn_v2/scrapers/_helpers.py` rather than reinventing date/int/string parsing.

### 3. Fix `parse()`

Edit the parser so it handles the live structure **and** still parses the golden
fixture. Re-run step 1 against the live source until `VALIDATE ok=True`. If the
live source itself is the moving target, replay your fix against the saved
snapshot the same way (swap `s.fetch()` for `open(snapshot,'rb').read()`).

### 4. Test

```bash
"$PY" -m pytest tests/test_<xx>.py -q     # the per-state test first
"$PY" -m pytest -q                        # then the full suite
```

Both must be green. (If an unrelated test fails only locally, lean on the GitHub
Actions run, but a broken *scraper* test is on you.)

### 5. Open a PR (never merge)

```bash
# Don't open a duplicate — this replaces the old 12h heal cooldown:
gh pr list --state open --search "scraper XX" --json number,title
```

If an open PR already exists for `XX`, stop and report it. Otherwise:

- Branch: `fix/scraper-XX-<yyyymmdd>`
- Commit: `fix(scraper): repair XX parser` (+ a one-line cause in the body)
- PR body: the original failure (error / row counts vs `expected_row_range`),
  the root cause (what the source changed), and what you changed. Note this is
  app-code only — no chart version bump (see `CLAUDE.md`).

### 6. Summarize

One line per state: `fixed (PR #N)` / `ok (no change)` / `skipped (fetch_failed)`
/ `existing PR #N` / `quiet (verified ...)` / `stale, unresolved (why)` /
`blocked|down since <date>, needs a person (why)` / `known offline (<issue>)` /
`back online, needs a person (...)`. Put the "needs a person" lines
first. End with a short roll-up.

---

## Running this as a loop or routine

- **One state, interactively:** `/heal-scraper CA`
- **Sweep all states, self-paced:** `/loop /heal-scraper`
- **Re-check on an interval:** `/loop 6h /heal-scraper`

### Unattended daily run

The op needs only the repo's venv, `git`, and `gh`: no cluster access (it
reproduces live). It runs headless every day at 06:30 America/Detroit as the
`daily-heal-scraper` CronJob in the homelab cluster (namespace `claude-tasks`),
about four hours after the nightly prod scrape (07:17 UTC). Its prompt,
schedule and `ALLOWED_TOOLS` allowlist live in `wielandtech-labs/w_homelab`
under `clusters/prod/apps/claude-tasks/tasks/daily-heal-scraper/`. It replaced
the workstation timer on 2026-11-30; keep any workstation copy off, or two runs
can open duplicate PRs.

Every run pushes its roll-up to the `claude-tasks` ntfy topic with the full
report attached, including states it checked and found quiet. The same report is
the pod log:

```bash
kubectl get jobs -n claude-tasks --sort-by=.metadata.creationTimestamp | grep heal
kubectl logs -n claude-tasks job/<job>
```

In headless `-p` mode the first un-allowlisted tool call is denied, not prompted,
so a new step that needs another command shows up as a `denied:` line in the pod
log: widen that task's allowlist narrowly rather than bypassing permissions.
Output is draft PRs for human review. Nothing deploys until you merge.
