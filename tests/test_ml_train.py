"""Weekly train -> gate -> score: promotion gates, drift, champion lifecycle."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import func, insert, select

from tests.ml_synthetic import population
from warn_v2.db.models import MlModelRun, Notice, RepeatRiskScore
from warn_v2.ml import backtest, report, train
from warn_v2.ml.events import build_events, load_notices
from warn_v2.ml.train import FoldScore, decide, psi, realized, train_and_score

# Trains models on a synthetic population: tens of seconds each in CI.
pytestmark = pytest.mark.slow

AS_OF = date(2023, 6, 1)
YEARS = [2015, 2018, 2021]
NOW = datetime(2023, 6, 1, 12, tzinfo=UTC)


def _fold(pr=0.6, ece=0.02, rule=0.55, year=2021, pooled=0.62):
    return FoldScore(year=year, pr_auc=pr, ece=ece, rule_pr_auc=rule, pooled_ex_2020=pooled)


@pytest.mark.parametrize(
    ("challenger", "champion", "promote", "why"),
    [
        (_fold(ece=0.08), None, False, "ECE"),
        (_fold(pr=0.50), None, False, "prior-events rule"),
        (_fold(), None, True, "no champion"),
        (_fold(), _fold(pr=0.9, year=2020, pooled=0.63), True, "new test year"),
        (_fold(), _fold(year=2020, pooled=0.70), False, "trails champion"),
        (_fold(pr=0.60), _fold(pr=0.65), False, "trails champion"),
        (_fold(pr=0.64), _fold(pr=0.65), True, "vs champion"),
    ],
)
def test_promotion_gates(challenger, champion, promote, why):
    ok, reason = decide(challenger, champion)
    assert ok is promote and why in reason


def test_psi_flags_a_shifted_distribution():
    rng = np.random.default_rng(0)
    ref = rng.beta(2, 8, 5000)
    assert psi(ref, rng.beta(2, 8, 5000)) < 0.02
    assert psi(ref, rng.beta(5, 5, 5000)) > 0.25
    assert np.isnan(psi(ref, np.array([])))


@pytest.fixture
def seeded(db, monkeypatch):
    monkeypatch.setattr(backtest, "MIN_TRAIN_EVENTS", 500)
    df = population(n_companies=2500)
    db.execute(insert(Notice), [
        {"notice_id": r.notice_id, "state": r.state, "employer": r.employer,
         "notice_date": r.notice_date.date(), "layoff_count": None
         if r.layoff_count != r.layoff_count else int(r.layoff_count),
         "closure_category": r.closure_category}
        for r in df.itertuples()
    ])
    db.commit()
    return db


def _run(db, tmp_path: Path, now=NOW):
    run = train_and_score(db, as_of=AS_OF, reports_dir=tmp_path, code_version="test",
                          years=YEARS, now=now)
    db.commit()
    return run, json.loads(run.metrics)


def _scores(db, version):
    return db.scalar(select(func.count()).select_from(RepeatRiskScore)
                     .where(RepeatRiskScore.model_version == version))


def test_champion_lifecycle(seeded, tmp_path, monkeypatch):
    db = seeded
    first, m1 = _run(db, tmp_path)
    assert first.promoted and first.decision == "no champion yet"
    # The survival model scores, not the classifier it replaced.
    assert first.algorithm == "hazard_gbm" and first.version.endswith("-hazard_gbm")
    assert (Path(first.artifact_path) / "model.joblib").exists()
    assert (tmp_path / "repeat_risk_backtest.md").exists()
    assert m1["open_events"] > 0 and m1["scores_written"] == m1["open_events"]
    assert _scores(db, first.version) == m1["open_events"]
    assert m1["champion_stuck"] is False
    # Recorded, but not held to 0.25: these synthetic scores bunch at 0 and 1,
    # where PSI's decile bins are too narrow to mean anything.
    assert m1["score_psi"] >= 0
    # The model's own history feature rides along, so the API can tell
    # first-time filers apart without re-deriving it.
    priors = db.scalars(select(RepeatRiskScore.prior_events)).all()
    assert 0 in priors and max(priors) > 0

    # A challenger that fails a gate: the old champion keeps scoring, and
    # the events it already scored aren't written twice.
    monkeypatch.setattr(train, "MAX_ECE", -1.0)
    second, m2 = _run(db, tmp_path, now=NOW + timedelta(days=7))
    assert not second.promoted and "ECE" in second.decision
    assert m2["scorer_version"] == first.version and m2["scores_written"] == 0
    assert m2["champion_stuck"] is False  # it can still score
    assert _scores(db, second.version) == 0

    # Passing again: the new version takes over and scores everything.
    monkeypatch.setattr(train, "MAX_ECE", 0.05)
    third, m3 = _run(db, tmp_path, now=NOW + timedelta(days=14))
    assert third.promoted and m3["scorer_version"] == third.version
    assert _scores(db, third.version) == m3["open_events"]

    # Superseded scores are pruned — except each event's first score, which
    # realized performance grades. v1 scored first, so all of v1 survives;
    # v3's rows were neither first nor current once v4 takes over.
    fourth, m4 = _run(db, tmp_path, now=NOW + timedelta(days=21))
    assert fourth.promoted and m4["scores_pruned"] == m3["open_events"]
    assert _scores(db, third.version) == 0
    assert _scores(db, first.version) == m1["open_events"]
    assert _scores(db, fourth.version) == m4["open_events"]
    assert db.scalar(select(func.count()).select_from(MlModelRun)) == 4

    # Strict JSON on disk and in the row (NaN -> null) for Grafana / the API.
    meta = (Path(fourth.artifact_path) / "metadata.json").read_text()
    assert "NaN" not in meta and "NaN" not in fourth.metrics


def test_champion_with_missing_artifact_is_replaced(seeded, tmp_path):
    db = seeded
    first, _ = _run(db, tmp_path)
    (Path(first.artifact_path) / "model.joblib").unlink()
    second, m2 = _run(db, tmp_path, now=NOW + timedelta(days=7))
    assert second.promoted and "artifact unusable" in second.decision
    assert m2["scorer_version"] == second.version


def _raise_champion_pr_auc(db, run):
    """Rewrite the champion's recorded fold so that any challenger trails it."""
    m = json.loads(run.metrics)
    m["latest_fold"]["pr_auc"] += 0.1  # past 1.0: synthetic data scores ~0.999
    run.metrics = json.dumps(m)
    db.commit()


@pytest.mark.parametrize("skew", ["sklearn", "feature_version"])
def test_worse_challenger_does_not_replace_an_unusable_champion(
    seeded, tmp_path, monkeypatch, skew
):
    """#623: a scikit-learn upgrade made the champion's artifact unusable, and
    that skipped the comparison with it. A FEATURE_VERSION bump is gated the same."""
    db = seeded
    first, m1 = _run(db, tmp_path)
    _raise_champion_pr_auc(db, first)
    if skew == "sklearn":
        monkeypatch.setattr(train.sklearn, "__version__", "0.0.0")
    else:
        monkeypatch.setattr(train, "FEATURE_VERSION", train.FEATURE_VERSION + 1)

    second, m2 = _run(db, tmp_path, now=NOW + timedelta(days=7))
    assert not second.promoted
    assert "trails champion" in second.decision and "artifact unusable" in second.decision
    # The stored scores stay, under the version that readers look up.
    assert m2["champion_stuck"] and m2["scorer_version"] == first.version
    assert m2["scores_written"] == 0 and m2["score_psi"] is None
    assert _scores(db, first.version) == m1["open_events"]


def test_survival_model_takes_over_from_a_classifier(seeded, tmp_path, monkeypatch):
    """The live champion is a classifier; its saved model must still load and
    score if the survival model is ever held back."""
    db = seeded
    real = report.choose
    with monkeypatch.context() as m:
        m.setattr(report, "choose", lambda result: {**real(result), "model": "gbm"})
        old, _ = _run(db, tmp_path)
    assert old.promoted and old.algorithm == "gbm"

    with monkeypatch.context() as m:
        m.setattr(train, "MAX_ECE", -1.0)
        held, m2 = _run(db, tmp_path, now=NOW + timedelta(days=7))
    assert not held.promoted and m2["scorer_version"] == old.version

    new, m3 = _run(db, tmp_path, now=NOW + timedelta(days=14))
    assert new.promoted and new.algorithm == "hazard_gbm"
    assert m3["scorer_version"] == new.version and _scores(db, new.version) > 0


def test_realized_grades_the_first_score_of_matured_events(seeded):
    db = seeded
    events = build_events(load_notices(db), as_of=AS_OF)
    lab = events[events["labelled"]].head(400)
    # First prediction: perfect. A later (re-)score of the same event is
    # inverted — realized performance must ignore it.
    for i, (k, t, y) in enumerate(zip(lab["company_key"], lab["t0"], lab["label"], strict=True)):
        db.add(RepeatRiskScore(model_version="v1", company_key=k, event_start=t.date(),
                               score=float(y), scored_at=NOW))
        db.add(RepeatRiskScore(model_version="v2", company_key=k, event_start=t.date(),
                               score=1.0 - float(y), scored_at=NOW + timedelta(days=i + 1)))
    db.commit()
    r = realized(db, events, AS_OF)
    assert r["n"] == 400 and r["pr_auc"] == pytest.approx(1.0)


def test_too_little_data_records_nothing(db, tmp_path):
    assert train_and_score(db, as_of=AS_OF, reports_dir=tmp_path, years=YEARS) is None
    assert db.scalar(select(func.count()).select_from(MlModelRun)) == 0
    assert not (tmp_path / "repeat_risk_backtest.json").exists()


def test_champion_built_for_other_features_is_unusable(seeded, tmp_path, monkeypatch):
    db = seeded
    first, _ = _run(db, tmp_path)
    monkeypatch.setattr(train, "FEATURES", [*train.FEATURES, "new_feature"])
    assert train._load(first) is None


def test_champion_built_for_other_feature_semantics_is_unusable(seeded, tmp_path, monkeypatch):
    first, _ = _run(seeded, tmp_path)
    assert train._load(first) is not None
    monkeypatch.setattr(train, "FEATURE_VERSION", train.FEATURE_VERSION + 1)
    assert train._load(first) is None


@pytest.mark.parametrize("stuck", [True, False])
def test_ml_train_exits_nonzero_after_recording_a_stuck_champion(
    db_session_factory, tmp_path, monkeypatch, stuck
):
    """#623: the Job must fail so that JobFailed fires, but the run row stays."""
    from click.testing import CliRunner

    from warn_v2 import cli

    def fake(session, **_):
        run = MlModelRun(
            model="repeat_risk", version="v2", created_at=NOW, data_as_of=AS_OF,
            algorithm="gbm", promoted=False, decision="x", artifact_path="/x",
            metrics=json.dumps({
                "scorer_version": "v1", "champion_stuck": stuck, "open_events": 1,
                "scores_written": 0, "scores_pruned": 0, "score_psi": None,
                "realized": {"n": 0},
            }),
        )
        session.add(run)
        return run

    monkeypatch.setattr(train, "train_and_score", fake)
    res = CliRunner().invoke(cli.main, ["ml-train", "--reports-dir", str(tmp_path)])
    assert res.exit_code == (1 if stuck else 0), res.output
    assert ("can't be loaded" in res.output) is stuck
    with db_session_factory() as s:
        assert s.scalar(select(func.count()).select_from(MlModelRun)) == 1
