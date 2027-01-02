# Model card: repeat-layoff risk

**Question.** An employer has just filed a WARN notice. What is the
probability that it files another one 1 to 12 months from now?

**Status.** Live on company pages. A weekly CronJob (`warn-v2 ml-train`) trains and scores. Since January 2027 the scores come from the [survival model](#survival-model-the-one-that-scores). The classifier described first is the model it replaced, and is still backtested next to it every week.

Code is in `warn_v2/ml/`. Reproduce the results with:

```
warn-v2 ml-backtest --from-jsonl notices.jsonl --out out/ --as-of 2026-10-12
```

Drop `--from-jsonl` to read from the database instead.

## Why this target

A WARN notice means jobs are lost now. A *second* notice within a year is the
pattern job seekers and local workforce boards care about most: a company still
shedding staff, or a closure rolling site by site. The question is answerable
from public data alone. It also produces calibrated probabilities that a product
can show honestly as tiers.

## Definition

| | |
|---|---|
| Unit | Employer **event**, not notice. One reduction in force is often filed as many notices (one per site, one per state, amendments). Per company, an event opens at its first notice (t0). Notices in the next 30 days belong to that event. The next notice after those 30 days opens a new event. |
| Company | `COALESCE(canonical_company_id, company_id)`, after the nightly consolidator's merges. Unlinked notices fall back to the normalized employer name. |
| Prediction time | t0. Features read only notices dated on or before t0. Same-day multi-site filings count as known at t0. |
| Label | The next event starts within (t0 + 30 d, t0 + 365 d]. |
| Censoring | An event gets a label only once its full 365 days have passed **and** its state's coverage counts as real data for every month in that window. A scraper hole would otherwise read as "never filed again" and plant false negatives. Coverage holes come from the Poisson mask in `warn_v2/outlook/coverage.py`. A Kaplan-Meier curve over all events cross-checks the labelled base rate. |
| Exclusions | Superseded rows, MS "Non-WARN" rows, SC 2013-2021 (dates there are year-only placeholders), and undated notices. Counts of 0 or below, or above 50,000, are treated as missing. |

### Features (all known at t0)

- **The filing itself:** notices and states filed on t0; log of affected workers (0 when no count was given, since valid counts are positive); closure share; notice-to-effective lead time from real source dates only (estimated dates are ignored; with none, the state's minimum notice period stands in and a flag is set).
- **Company history:** notices in the prior 1 and 3 years; number of prior events; days since the previous notice; prior affected workers; distinct prior states.
- **Context:** the state (categorical); how many years the state has been covered (left truncation: a "first-time filer" in a newly covered state may simply be unobserved); the state's and the nation's filing pace over the trailing 90 days; month of the year.

**Deliberately excluded:**

- **Enrichment fields** (NAICS, employee count, corporate parent). They are present-day snapshots, not point-in-time values: a company's current headcount already reflects the layoffs being predicted. Some of them are also provider-licensed.
- **BLS series.** They would need publication-lag alignment, and the regional pace features carry most of the same macro signal. Both groups are candidates for an ablation study.

## Evaluation design

- **Rolling origin.** For each test year Y:
  - train on events whose label was already known on January 1 of Y (t0 + 365 d < Y);
  - test on the labelled events that open in Y.
  - Test years never overlap, and no fold sees an outcome from its own future.
- **Candidates:**
  - base rate (the floor);
  - **"filed in the last 3 years"**, the first rule an analyst would write by hand;
  - **"count of prior events"**, the strongest hand rule found, and the real bar to clear;
  - L2 logistic regression;
  - HistGradientBoosting.
  - Hyperparameters are fixed and untuned, so no model was tuned on test years.
- **Calibration.** Platt scaling, fitted on the most recent training year by a model that never saw that year.
  - Isotonic was tried first. Its step function ties scores and lost about 0.05 PR-AUC in ranking, so it was dropped.
- **Metrics.**
  - Primary: PR-AUC, since positives are about 20%.
  - Also reported: ROC-AUC, precision at the top 10%, Brier score, and ECE over equal-frequency deciles.
  - Results are pooled across folds, both with and without 2020, a regime of its own.
  - 95% confidence intervals come from a **company-clustered bootstrap**. Events from one employer are correlated, so an event-level bootstrap would overstate certainty.
- **Model choice.** Logistic regression unless gradient boosting's PR-AUC advantage has a confidence interval that excludes zero both pooled *and* without 2020: the simpler model wins ties, and one atypical year can't decide.
- **Survival model.** It scores unless the chosen classifier's PR-AUC is higher with a confidence interval that excludes zero.
- **GBM settings.** A fixed 150 iterations with no built-in early stopping. sklearn's early stopping holds out a *random* 10%, which shares companies with the training rows and would stop optimistically.

## Results (classifier)

Snapshot of the public API taken 2026-10-12: 85,562 notices → 41,862 companies → 62,040 events, of which 54,932 are labelled. Prevalence is 0.200, and the Kaplan-Meier 365-day repeat rate is also 0.200. There are 15 test years, 2010 to 2024. The full report, with per-fold and per-slice tables, is [repeat-risk-backtest-2026-10-12.md](repeat-risk-backtest-2026-10-12.md).

| model | PR-AUC (95% CI) | PR-AUC ex-2020 | ROC-AUC | P@10% | ECE |
|---|---|---|---|---|---|
| base rate | 0.173 | 0.216 | — | 0.197 | 0.046 |
| filed in last 3 years | 0.524 (0.476 to 0.565) | 0.580 | 0.759 | 0.709 | — |
| count of prior events | 0.568 (0.523 to 0.607) | 0.620 | 0.787 | 0.709 | — |
| logistic regression | 0.576 (0.530 to 0.617) | 0.631 | 0.782 | 0.694 | 0.022 |
| **gradient boosting** | **0.594 (0.550 to 0.632)** | **0.644** | 0.799 | 0.711 | **0.014** |

- **Model choice:** gradient boosting minus logistic regression is +0.018 PR-AUC [+0.013, +0.025] pooled and +0.013 [+0.007, +0.019] without 2020. Both intervals exclude zero, so the rule picks gradient boosting.
- **Where the signal is:** almost all of it is in company history. `prior_events` alone is worth ΔPR-AUC 0.24, which is why the "count of prior events" rule is the real competitor. The model's lift over it is modest but clear: +0.027 PR-AUC [+0.021, +0.034].
- **First-time filers:** the model is near chance for them (PR-AUC 0.111 against prevalence 0.079), and they are about two thirds of events. **The product should show "not enough history" for them rather than a score.**
- **Calibration:** after Platt scaling it holds across deciles, from 0.04 to 0.73 predicted against 0.06 to 0.71 observed. The top deciles run slightly hot, by about 0.02.
- **A bug the backtest caught:** in a leap-year fold, the calibration set had shrunk to the filings from one day. The fix is in `fit()`, and a regression test covers it.

## Operation

The weekly run (`warn_v2/ml/train.py`, chart value `mlTrain`, Sundays 05:41, after the consolidator):

1. Rebuilds the dataset and reruns the backtest. The report is written to `<reports>/repeat_risk_backtest.{json,md}`.
2. Fits the chosen algorithm: the **challenger**. The survival model learns from every event, a classifier only from the labelled ones. It is saved to `<reports>/models/repeat_risk/<version>/` along with its backtest and metadata.
3. **Promotes** it only if all three gates pass on the latest test year:
   - ECE ≤ 0.05;
   - PR-AUC at or above the prior-events rule's;
   - when the champion was graded on the same year, PR-AUC no more than 0.02 below the champion's.

   When a new test year has opened, the third gate compares the pooled PR-AUC without 2020 instead.

   Otherwise the previous champion keeps scoring.

   **When the champion's artifact can't be used** (missing file, another scikit-learn version, other features), the gates are the same. The champion's metrics come from its `ml_model_runs` row, not from the artifact.
   - The challenger passes: it is promoted, and the decision notes "artifact unusable".
   - The challenger fails: nothing is promoted. The site keeps the champion's stored scores, and new events get no score. The run is recorded with `champion_stuck: true` and `ml-train` exits with an error, so the `JobFailed` alert fires. This repeats every week until a challenger passes or the old artifact loads again (for example, after the scikit-learn upgrade is reverted).

   **A `FEATURE_VERSION` or feature-list change** makes the old artifact unusable, so it follows the same rule. The question and the labels don't change, so the two PR-AUCs can be compared. If a change is meant to lower PR-AUC, such as removing a leak, raise `CHAMPION_TOLERANCE` in a reviewed PR until the new model is promoted.
4. **Scores** every event whose horizon is still open with the champion, into `repeat_risk_scores`. Features are fixed at t0, so a version scores each event only once.
5. **Records monitoring** on the `ml_model_runs` row, exported as `warn_ml_*` gauges by the DB-backed collector:
   - the challenger's backtest PR-AUC and ECE;
   - **PSI** of today's scores against the champion's own backtest scores (above 0.25 means the inputs moved);
   - **realized PR-AUC**: each event's *first* score, graded once its horizon has closed and its label is in. It stays empty until scores are a year old.

## How it is shown

`GET /api/companies/{id}/repeat-risk` (and a "Repeat-filing risk" card on the company page) returns the champion's score for the employer's latest filing whose 12-month window is still open. It 404s while `repeatRisk.public` is off.

- **Prior filers** get a tier from the calibrated probability: low below 0.15, moderate below 0.35, high at 0.35 and above. The base rate is about 0.20. The card shows the percentage next to that base rate.
- **First-time filers** get `insufficient_history` and **no number**. The backtest puts the model near chance for them, so a score would be false precision.
- **No open filing** (the last one is over a year old): nothing is shown.
- `GET /api/reports/repeat-risk` serves the headline backtest numbers from the latest weekly run.

## Survival model (the one that scores)

Code: `warn_v2/ml/survival.py`. Run it with:

```
warn-v2 ml-survival-backtest --from-jsonl notices.jsonl --out out/ --as-of <date>
```

It writes `repeat_risk_survival.{json,md}`, with the time-dependent metrics below. The weekly job backtests only its 365-day answer.

**Why.** The classifier only learns from events whose whole 365-day window is observed and covered. In fold Y it never sees an event that opened in the year before Y. It also drops every event whose state had a coverage hole anywhere in its window. A survival model keeps both kinds and uses each one for as long as it was actually observed. It also answers questions the classifier can't, such as P(repeat within 90 or 180 days).

**Design.**
- **Time axis.** Days since t0, in 30-day intervals from day 30 to day 365. A repeat can't start before day 30, because notices inside that window join the same event.
- **Censoring.** `followup_days` (from `build_events`) is the earlier of the data cutoff and the first day of the first uncovered month in the event's state. In fold Y every event is also censored at Jan 1 of Y.
- **Risk set.** One person-period row per interval the event is still at risk in **and observed to the end of**.
  - An interval cut short by censoring is dropped, even if the repeat landed inside it.
  - The naive rule (keep it when the repeat is inside) makes the risk set depend on the outcome. On synthetic data it more than doubled the gradient-boosted hazards for the newest cohorts, which sit right next to every test year (F(180) 0.81 against 0.44 observed). A regression test pins this down.
- **Models.**
  - A life table per prior-events bucket, the survival version of the "count of prior events" rule.
  - Hazard logistic regression, with one dummy per interval.
  - Hazard gradient boosting, with the classifier's fixed settings plus the interval as a feature.
  - F(t) = 1 − ∏(1 − h).
- **Same folds as the classifier.** The classifier is refitted in every fold and scored on the same events.
- **Metrics.**
  - Ranking and calibration: F(365) on the classifier's own labelled test events (PR-AUC, Brier, ECE).
  - Time-dependent, on every test-year event, with censoring handled by inverse-probability-of-censoring weights from a Kaplan–Meier fit of the censoring distribution:
    - Uno's C-index at 365 days;
    - Brier score at 90, 180 and 365 days;
    - the integrated Brier score (IBS).
  - These estimators are unit-tested against hand counts, a brute-force O(n²) C-index, and statsmodels' Kaplan–Meier.
- **Decision rule.** Adopt the hazard GBM only if both hold:
  - its PR-AUC gap to the classifier is not significantly negative (the company-clustered 95% CI reaches zero);
  - it has a lower 365-day IPCW Brier score.

  Otherwise it stays a research result, and the 90/180-day curves are its only product use.

**Results.** Production run of 2026-10-13: 62,006 events, test years 2010 to 2024. Brier@365, IBS and C@365 are IPCW.

| model | PR-AUC (95% CI) | ECE | Brier@90 | Brier@180 | Brier@365 | IBS | C@365 |
|---|---|---|---|---|---|---|---|
| life table | 0.491 (0.454 to 0.526) | 0.022 | 0.073 | 0.101 | 0.119 | 0.100 | 0.754 |
| hazard logistic regression | 0.583 (0.534 to 0.626) | 0.014 | 0.069 | 0.096 | 0.115 | 0.096 | 0.764 |
| **hazard gradient boosting** | **0.609 (0.564 to 0.649)** | 0.016 | 0.066 | 0.092 | **0.112** | 0.092 | 0.787 |
| classifier (gradient boosting) | 0.597 (0.551 to 0.638) | **0.008** | — | — | 0.113 | — | 0.777 |

- **The decision rule passes.** The hazard GBM's PR-AUC is 0.011 higher [0.008, 0.015], and its Brier@365 is lower, though only by 0.001. The classifier is still better calibrated by ECE.
- **It holds on the new company grouping.** With `--er-keys` on 2027-01-01 (test years 2010 to 2025), the gap is 0.009 [0.007, 0.013] and Brier@365 is 0.134 against 0.136.
- **The weekly job's own backtest agrees.** Public snapshot of 2027-01-02 (64,658 events, test years 2010 to 2025):

  | model | PR-AUC (95% CI) | PR-AUC ex-2020 | P@10% | Brier | ECE |
  |---|---|---|---|---|---|
  | count of prior events | 0.588 (0.549 to 0.625) | 0.633 | 0.749 | — | — |
  | classifier | 0.619 (0.578 to 0.654) | 0.662 | 0.764 | 0.128 | **0.009** |
  | **survival model** | **0.630 (0.590 to 0.665)** | **0.673** | **0.774** | **0.126** | 0.014 |

  The gap is 0.011 [0.008, 0.013]. In the newest test year, 2025, the two are about equal (0.687 and 0.685).
- **What changes on the site.** Of 1,151 open filings by employers with a history, 130 (11%) move to a neighbouring tier. None moves between low and high. Half of the scores move by less than 3 points.
- **No calibrator.** The survival model's probabilities are used as they come. The two highest deciles run about 3 points hot (0.81 predicted, 0.77 observed).

**Limitation shared with the classifier.** Coverage holes are found with hindsight. The mask that cuts `followup_days` (and gates the classifier's labels) is computed from every notice up to `as_of`, so whether a month before a fold's cutoff counts as a hole can depend on filings after that cutoff. A retrain on Jan 1 of Y would see a slightly different censoring pattern than the backtest assumes. Per-fold masks would remove this, at the cost of recomputing coverage for every fold.

## Known limitations

- **Notice date is not arrival date.** Historical backfills were scraped years after the fact, so "dated on or before t0" is the best available point-in-time proxy. It is not a replay of what was known on t0.
- **Entity resolution uses hindsight.** `canonical_company_id` is today's merge graph. A company's early notices may only be linked because of names seen later, which slightly inflates the history features.
- **One state's coverage gates each label.** An employer that files again in a state with a coverage hole may be recorded as a negative.
- **State mix.** CA alone is about a quarter of all events, and the per-state slices show where the model is weaker.
- **Calibrator/model mismatch (classifier only).** Platt is fitted on a probe model that hasn't seen the last 365 days, then applied to the model refitted on everything. Out-of-fold ECE is small (0.014), but the gap sits exactly on the most recent year. The production job (PR 2) should measure this directly.
- **Regime shift.** 2020 is a different world: high volume and low repeat rate. Calibration fitted on the year before or after it drifts.
- **Scope of use.** These are statements about historical filing patterns, not forecasts of any company's decisions. Show them as risk tiers with this card linked, never as a verdict on a named employer.
