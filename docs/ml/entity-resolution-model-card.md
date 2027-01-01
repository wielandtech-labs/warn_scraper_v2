# Model card: learned entity resolution

**Question.** Two `Company` rows: are they the same employer?

**Status.** Research. `warn-v2 ml-er-eval` measures the model against today's consolidator. `warn-v2 ml-er-suggest` can propose merges to the admin merge page, and it is run by hand only once the gold evaluation backs the model. Nothing in the pipeline writes `canonical_company_id`; only an admin's Accept does, through the normal merge override.

Code is in `warn_v2/ml/er/`.

```
warn-v2 ml-er-sample --reports-dir /var/reports   # er/gold_candidates.csv, for labelling
warn-v2 ml-er-eval   --reports-dir /var/reports   # er/er_eval.{json,md}; uses er/gold.csv if present
```

Both read the database only. Run them in-cluster on the read-only `warn_ml_ro` role.

## Why

Every per-company number on the site depends on how notices are grouped into companies: rollups, the top-employers list, and above all the repeat-risk model. In that model, `prior_events` alone is worth ΔPR-AUC 0.24, and its card lists entity resolution as a known limitation.

The nightly consolidator (`warn_v2/scripts/consolidate_companies.py`) merges rows in two ways:
- they share a provider unique id;
- their normalized names are identical.

Both miss the common WARN case: an employer **without** a unique id whose filings spell it differently. For example, `KMART CORPORATION # 7435`, `Kmart Corp - Dover DC` and `K-Mart Corporation` are one employer, but the consolidator sees three.

## Pipeline

| step | module | what it does |
|---|---|---|
| Profiles | `records.py` | One per raw `Company` row: its name variants, plus what its notices say (states, cities, ZIPs, geocoded sites, filing dates, size). |
| Blocking | `blocking.py` | Union of three candidate generators: char-trigram TF-IDF k-NN on the name, first significant token × state, and shared rare tokens. Blocks over 100 rows are skipped. Reports pair completeness and reduction ratio. |
| Features | `features.py` | 21 pairwise features, symmetric in (a, b): name similarity (Jaro–Winkler, token-set, char/word TF-IDF cosine, dba cross-match, acronyms, conflicting store numbers, IDF of the rarest shared token, name frequency) and filing evidence (state Jaccard, shared city/ZIP, nearest sites in km, same-day filings in one state, date-range overlap and gap, sizes). |
| Labels | `labels.py` | Weak labels from enrichment. The same unique id is positive. Different ids are negative, unless the two rows also share the same normalized name *and* website (exactly the consolidator's Boeing exception). A shared website alone doesn't count, because subsidiaries list the parent's site and some rows carry a platform domain. Admin merge overrides are gold positives. |
| Matcher | `model.py` | HistGradientBoosting with fixed settings, cross-fitted with folds **grouped by connected component** of the positive weak-label graph. Platt calibration is fitted on the out-of-fold scores. Unlabelled pairs are scored by the average of the fold models, the same models the calibrator was fitted on, rather than by a model refitted on everything. |
| Clustering | `cluster.py` | Greedy **average linkage** (heap-driven) inside components of pairs scoring ≥ 0.2, merging while the average pair score is ≥ 0.5. Unscored pairs count as 0. Components over 2,000 rows fall back to single linkage at 0.5. Both honour cannot-links. Connected components at 0.5 is the baseline. |
| Evaluation | `evaluate.py` | Pairwise PR-AUC and P/R/F1, and B-cubed P/R/F1, each split into enriched pairs and the rest. |

### Leakage rules

- **No enrichment field is a feature.** That means unique id, website, parent ids, NAICS and headcount. The weak labels come from the same enrichment, so a model that saw them would learn the labeller instead of the employer. It would also be useless on the unenriched rows it exists for.
  - `features.INPUT_COLUMNS` is the allowlist of profile columns the features may read.
  - A test scrambles every enrichment column and checks that the features don't move.
- **Group folds.** If A=B and B=C are both labelled, a random split could train on A=B and test on B=C. The model would then score the test pair by recognising the company, not by matching evidence. Splitting by connected component keeps whole companies on one side.
- **The baseline doesn't see the gold.** The heuristic baseline replays the consolidator's own code (`heuristic_merge_map`, shared with production) *without* admin overrides, because overrides are gold labels.

### Two ways to cluster

- **model:** pair scores only. This is what the model knows from filings alone.
- **system:** pair scores plus unique-id agreement as must-link and disagreement as cannot-link, plus the admins' decisions.
  - A merge override is a must-link.
  - A keep-separate override cannot-links the company to every candidate partner, except rows an admin merged into it.
  - This is what would run in production, and it is the fair comparison with the heuristic, which also uses unique ids.
  - Because system mode takes overrides as input, override recall is reported only for the other clusterings.

## Evaluation and the gold set

Weak labels exist only where *both* rows are enriched. Those are mostly large, clean names, so weak-label metrics flatter the model on exactly the pairs where it matters least. The gold set fixes that:

1. `ml-er-sample` writes about 400 pairs to `<reports>/er/gold_candidates.csv`.
   - 90% are candidate pairs, stratified by model score band (0–0.1, 0.1–0.3, 0.3–0.7, 0.7–0.9, 0.9–1) × enriched/unenriched.
   - 10% are **pairs blocking dropped**, found by a looser trigram search (band `unblocked`). Without them, gold blocking recall would be 1 by construction. Pairs outside even the looser search stay invisible, so the reported figure is an upper bound.
   - Each row carries both names, states, cities, date ranges, notice counts and up to three addresses.
2. **Labelling.** Claude labels every pair `same` = 1, 0 or ? (skip), with a one-line reason, without using the matcher's score. A second Claude pass labels the same pairs blind to the first labels and to the score. Pairs the two disagree on become `?`. The agreement rate is under Results.
3. The labelled file goes back to `<reports>/er/gold.csv`. It never enters the repository, because it pairs real employer names with judgements. Only aggregate metrics leave the cluster.

## Operation: suggestions and the feedback loop

1. **Propose.** `warn-v2 ml-er-suggest [--min-score 0.8] [--limit 200] [--dry-run]` fits the matcher, builds the system clustering, and finds every cluster that spans two or more *current* groups (a current group is a root company plus whatever `canonical_company_id` points at it).
   - Each smaller group is proposed for merging into the group with the most notices, but only if the model put the **whole** smaller group in that cluster. Accepting moves the whole group, so a group the model split is never proposed on the strength of part of it.
   - A proposal is kept only if the average pair score between the two groups (unscored pairs count as 0, the same rule the clustering uses) reaches `--min-score`.
   - Pairs an admin already decided are skipped. Keep-separate overrides and **rejected** suggestions become cannot-links between the two whole groups, so the clustering can't rejoin them through a third group either. That includes the `--er-keys` remap below.
   - The open queue in `company_merge_suggestions` is replaced each run. Every update and delete is conditioned on the row still being open, so a decision an admin makes mid-run is never lost.
   - It needs read-write database access (`warn-v2-db`), but writes only that one table.
2. **Decide.** The admin merge page (`/admin/companies`) lists open suggestions, strongest first, with each group's notice count and states.
   - **Accept** writes the same `CompanyMergeOverride` a manual merge would, then reconciles.
     - It only proceeds while the company is still the root of its group. Otherwise the suggestion is stale (409) until the next run.
     - It withdraws the company's other open suggestions.
     - The row is locked, so two admins can't decide the same suggestion at once.
   - **Accept all** does the same for every suggestion listed under one target, in one step. It sends the ids on screen, so a suggestion the admin hasn't seen is never accepted, and it skips stale ones.
   - **Reject** records the decision and writes no override. A keep-separate override would also undo that company's other merges.
3. **Learn.** `ml-er-eval` turns every decided suggestion into extra gold pairs and reports them in their own section.
   - A decision covers two whole groups. A rejection labels the pairs across the two groups as different. An accept labels the accepted row against the rest of the joined group as the same company.
   - Each decision contributes at most 25 pairs.
   - Only the model's own high-scoring proposals ever reach an admin, so this set is biased toward hard positives and flatters precision. It complements the gold set; it doesn't replace it.
   - System mode takes accepted merges as constraints, so it is left out of that section.
   - The read-only `warn_ml_ro` role needs SELECT on `company_merge_suggestions`. Until that grant exists, the section is skipped.

### Downstream: the repeat-risk models on the new grouping

`warn-v2 ml-backtest --er-keys` and `warn-v2 ml-survival-backtest --er-keys` group notices by the system clustering instead of today's canonical companies. They write `repeat_risk_backtest_er.*` and `repeat_risk_survival_er.*` next to the standard reports.

Merging employers changes the events themselves: one history replaces two, so `prior_events` grows and some "first-time filers" disappear. The two runs are therefore compared side by side (PR-AUC with confidence intervals, prevalence, share of first-time filers), not event by event.

## Results

In-cluster run of 2027-01-01: 55,868 company rows (34,069 enriched) → 474,912 candidate pairs (reduction ratio 0.9997).

**Gold set.** 400 pairs: 216 same, 149 different, 35 skipped. The two labelling passes agreed on 391 of 400 (98%), and on 365 of the 366 pairs where both gave a definite answer.

**Headline: `system` (what would run in production) against `heuristic` (today's consolidator).** Pairwise, on the 365 decided pairs:

| slice | n | heuristic P / R / F1 | system P / R / F1 |
|---|---|---|---|
| unenriched | 129 | — / 0.000 / — | 0.907 / 0.684 / **0.780** |
| enriched | 236 | 0.985 / 0.818 / 0.893 | 0.984 / 0.799 / 0.882 |
| all | 365 | 0.985 / 0.602 / 0.747 | 0.965 / 0.769 / **0.856** |

B-cubed over the gold mentions: heuristic 0.825 / 0.878 / 0.850, system 0.803 / 0.930 / 0.862.

- **The gain is on unenriched pairs,** which is what the model was built for. The heuristic finds none of the 57 same-employer pairs there, and `system` finds 39 of them with 4 wrong merges. That meets the bar for running `ml-er-suggest`.
- **Enriched pairs and B-cubed are ties** under the 0.05 rule in Known limitations.
- **Precision is why an admin decides.** About 1 in 11 `system` merges on the unenriched slice is wrong. The gold sample is stratified by score band, so these rates describe the sample, not every merge in production.
- **Scale.** `heuristic` merges away 12,192 rows, `system` 16,056. They share 87,673 merged pairs; 2,954 are only in `heuristic` and 19,539 only in `system`.

**Matcher.** PR-AUC 0.962 on weak labels (out of fold), and 0.971 on gold (0.980 enriched, 0.951 unenriched). Jaro–Winkler alone gets 0.547 and 0.754.

**Blocking recall.** 0.977 on gold positives (an upper bound, see above), 0.723 on weak positives and 0.595 on admin overrides. So more than a quarter of the weak positives never reach the matcher. Why hasn't been looked into.

**Downstream: no measurable gain for the repeat-risk model.** The classifier backtest on today's grouping (2026-12-27) against the new one (2027-01-01):

| | today's grouping | `--er-keys` |
|---|---|---|
| companies | 42,337 | 38,493 |
| events | 66,383 | 63,774 |
| labelled prevalence | 0.221 | 0.240 |
| first-time filers, share of test events | 64% | 60% |
| gradient boosting PR-AUC (95% CI) | 0.613 (0.571 to 0.648) | 0.611 (0.574 to 0.644) |

The second run also tests 2025, so the pooled rows don't cover the same years. Year by year over 2010 to 2024, the new grouping scores higher in 4 of 15 years and lower in 11, mostly by 0.01 or less. The case for merging is correct company pages and totals, not better forecasts.

## Known limitations

- **"Same employer" is a judgement call.** Franchisees, subsidiaries and divisions sit between "same" and "different". The gold labels treat a different legal entity as different, and leave corporate-family rollup to `parent_group_key`.
- **Weak-label bias.** The training labels cover enriched pairs only. The unenriched slice of the gold set measures how well that transfers.
- **Gold set size.** About 400 pairs gives wide intervals, so read differences under ~0.05 F1 as ties.
- **Blocking ceiling.** A pair that blocking never proposes can't be merged. Blocking recall is reported against weak positives, admin overrides and gold positives.
