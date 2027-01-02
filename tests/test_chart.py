"""Rendered-manifest checks for charts/warn-v2, one per way the chart broke prod.

Needs the ``helm`` binary, so it is skipped without one; CI's `chart` job runs it.
Sees chart defaults only: prod's overrides live in w_homelab's HelmRelease.
"""
from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")

_CHART = Path(__file__).resolve().parents[1] / "charts" / "warn-v2"

# Every optional part on, so that every template renders.
_VALUES = {
    "image": {"tag": "test"},
    "scraper": {
        "hotStates": {"enabled": True, "states": "CA"},
        "slowStates": {"enabled": True, "states": "WY"},
    },
    "api": {"ingress": {"enabled": True}},
    "enricher": {"providerImage": "example.test/provider:test"},
    "bqExport": {"enabled": True, "project": "test"},
    "ask": {"provider": "deepseek"},
    "tracing": {"endpoint": "http://tempo.test:4318"},
} | {
    key: {"enabled": True}
    for key in (
        "providerStorage", "consolidator", "pdfStorage", "pdfDownloader", "geoBackfill",
        "noticeEnricher", "crossCheck", "bls", "smtp", "alertDigest", "audit",
        "socialAlerts", "reportStorage", "sentimentReport", "mlTrain", "publicMirror",
        "signup", "stripe", "news", "newsArchive",
        "newsVetting", "evidenceVectors",
    )
}


@pytest.fixture(scope="module")
def manifests(tmp_path_factory: pytest.TempPathFactory) -> list[dict]:
    values = tmp_path_factory.mktemp("chart") / "values.yaml"
    values.write_text(yaml.safe_dump(_VALUES))
    out = subprocess.run(
        ["helm", "template", "warn-v2", str(_CHART), "-f", str(values)],
        check=True, capture_output=True, text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def _jobs(manifests: list[dict]) -> dict[str, dict]:
    """Job spec by name, for Jobs and CronJobs."""
    return {
        d["metadata"]["name"]: (
            d["spec"]["jobTemplate"]["spec"] if d["kind"] == "CronJob" else d["spec"]
        )
        for d in manifests
        if d["kind"] in ("Job", "CronJob")
    }


def _containers(manifests: list[dict]) -> Iterator[tuple[str, dict]]:
    pods = {name: job["template"]["spec"] for name, job in _jobs(manifests).items()}
    pods |= {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for d in manifests
        if d["kind"] == "Deployment"
    }
    for name, pod in pods.items():
        for c in pod.get("initContainers", []) + pod["containers"]:
            yield f"{name}/{c['name']}", c


def _one(manifests: list[dict], kind: str) -> dict:
    (doc,) = [d for d in manifests if d["kind"] == kind]
    return doc


def test_every_template_renders(manifests: list[dict]) -> None:
    """Keeps _VALUES honest: a template that is off here is one nothing checks."""
    cron = {d["metadata"]["name"] for d in manifests if d["kind"] == "CronJob"}
    templates = {p.name for p in (_CHART / "templates").glob("*cronjob*.yaml")}
    # scraper-tier-cronjobs.yaml holds two (hot, slow).
    assert len(cron) == len(templates) + 1, sorted(cron)


def test_api_is_reached_by_port_number(manifests: list[dict]) -> None:
    """2026-10-13: a ports edit patched the whole list away; the probes and Service
    named the port, so warnindex.com returned 503 (#357, #358)."""
    (container,) = _one(manifests, "Deployment")["spec"]["template"]["spec"]["containers"]
    (port,) = {p["containerPort"] for p in container["ports"]}
    assert isinstance(port, int)
    for probe in ("readinessProbe", "livenessProbe"):
        assert container[probe]["httpGet"]["port"] == port
    assert [p["targetPort"] for p in _one(manifests, "Service")["spec"]["ports"]] == [port]


def test_list_merge_keys_are_unique(manifests: list[dict]) -> None:
    """Two entries sharing a merge key make Helm's upgrade patch drop both (#357)."""
    for name, c in _containers(manifests):
        for field, key in (("ports", "containerPort"), ("env", "name")):
            keys = [entry[key] for entry in c.get(field, [])]
            assert len(keys) == len(set(keys)), f"{name}: duplicate {field} {keys}"


def test_api_rollout_keeps_the_old_pod_until_the_new_one_is_ready(manifests: list[dict]) -> None:
    """The live strategy had drifted to Recreate, so a bad spec killed the only pod (#360)."""
    strategy = _one(manifests, "Deployment")["spec"]["strategy"]
    assert strategy["type"] == "RollingUpdate"
    assert strategy["rollingUpdate"]["maxUnavailable"] == 0


def test_api_keeps_serving_while_traefik_drops_it(manifests: list[dict]) -> None:
    """The #602 rollout gave 502s: the old pod stopped before Traefik had
    stopped sending it requests."""
    pod = _one(manifests, "Deployment")["spec"]["template"]["spec"]
    delay = pod["containers"][0]["lifecycle"]["preStop"]["sleep"]["seconds"]
    # What is left of the grace period is for requests still running.
    assert 5 <= delay <= pod.get("terminationGracePeriodSeconds", 30) - 15


def test_no_container_starts_through_uv(manifests: list[dict]) -> None:
    """2026-11-10: `uv run` tried to rebuild the venv as a non-root user, the migrate
    hook failed, and every deploy rolled back (#475)."""
    for name, c in _containers(manifests):
        command = c.get("command", []) + c.get("args", [])
        assert "uv" not in {Path(str(word)).name for word in command}, f"{name}: {command}"


def test_every_container_has_requests_and_limits(manifests: list[dict]) -> None:
    """The migrate hook had none (#381)."""
    for name, c in _containers(manifests):
        for kind in ("requests", "limits"):
            assert set(c["resources"][kind]) >= {"cpu", "memory"}, f"{name}: {kind}"


def test_api_memory_default_is_above_the_oom_line(manifests: list[dict]) -> None:
    """256Mi OOMKilled the API on 2026-07-07 (#185)."""
    (container,) = _one(manifests, "Deployment")["spec"]["template"]["spec"]["containers"]
    limit = container["resources"]["limits"]["memory"]
    assert limit.endswith("Mi") and int(limit[:-2]) >= 512


def test_finished_jobs_expire(manifests: list[dict]) -> None:
    """Failed migrate hooks and CronJob pods piled up (#463, w_homelab#1805)."""
    for name, job in _jobs(manifests).items():
        assert job.get("ttlSecondsAfterFinished"), name


def test_sweeping_jobs_do_not_retry(manifests: list[dict]) -> None:
    """A retry re-scraped all ~47 sources because one state had failed (#100)."""
    sweeping = {
        n: j["backoffLimit"] for n, j in _jobs(manifests).items()
        if "-scraper" in n or n.endswith("-pdf-downloader")
    }
    assert len(sweeping) == 4
    assert set(sweeping.values()) == {0}, sweeping


def test_enricher_has_a_deadline(manifests: list[dict]) -> None:
    """2026-09-17: a hung run plus concurrencyPolicy Forbid cost ~3 days (#310)."""
    (job,) = [j for n, j in _jobs(manifests).items() if n.endswith("-enricher")
              and not n.endswith("notice-enricher")]
    assert job["activeDeadlineSeconds"] > 0


def test_shared_volumes_are_not_iscsi(manifests: list[dict]) -> None:
    """2026-07-06: iSCSI attached to several nodes served stale data (#182)."""
    shared = {
        d["metadata"]["name"]: d["spec"]["storageClassName"]
        for d in manifests
        if d["kind"] == "PersistentVolumeClaim" and "ReadWriteMany" in d["spec"]["accessModes"]
    }
    assert len(shared) == 4
    assert all("nfs" in cls for cls in shared.values()), shared


def test_smtp_login_comes_from_the_secret(manifests: list[dict]) -> None:
    """A username hard-coded in values failed SMTP auth with a 535 (#78)."""
    (container,) = _one(manifests, "Deployment")["spec"]["template"]["spec"]["containers"]
    env = {e["name"]: e for e in container["env"]}
    for name in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD"):
        assert env[name]["valueFrom"]["secretKeyRef"]["name"] == "warn-v2-smtp"
    assert "SMTP_FROM" not in env


def test_an_offline_state_neither_fails_the_scrape_nor_pages(manifests: list[dict]) -> None:
    """One dead source (MS, 2026-12) failed every daily Job, and its alert muted
    the ones that say the whole scraper has stopped."""
    args = _jobs(manifests)["warn-v2-warn-v2-scraper"]["template"]["spec"]["containers"][0]["args"]
    assert args[args.index("--tolerate") + 1] == "GA,MS"
    (group,) = _one(manifests, "PrometheusRule")["spec"]["groups"]
    rules = {r["alert"]: r["expr"] for r in group["rules"]}
    for alert in ("WarnScraperFailing", "WarnScrapeStale", "WarnStateSilent"):
        assert 'state!~"MS"' in rules[alert]
    assert 'state=~"MS"' in rules["WarnOfflineSourceBack"]


def test_questions_use_the_chosen_providers_own_key(manifests: list[dict]) -> None:
    (container,) = _one(manifests, "Deployment")["spec"]["template"]["spec"]["containers"]
    env = {e["name"]: e for e in container["env"]}
    assert env["ASK_PROVIDER"]["value"] == "deepseek"
    assert env["ASK_DEEPSEEK_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "warn-v2-ask", "key": "deepseek-api-key"}
    assert "ASK_CLAUDE_API_KEY" not in env
    (group,) = _one(manifests, "PrometheusRule")["spec"]["groups"]
    assert {"WarnAskBudgetHigh", "WarnAskBudgetReached", "WarnAskProviderStopped",
            "WarnAskFailing"} <= {r["alert"] for r in group["rules"]}


def test_every_job_and_the_api_send_traces(manifests: list[dict]) -> None:
    """Only the API samples: a scrape must be there whole (w_homelab#2930)."""
    for name, c in _containers(manifests):
        env = {e["name"]: e.get("value") for e in c.get("env", [])}
        assert env.get("OTEL_EXPORTER_OTLP_ENDPOINT") == "http://tempo.test:4318", name
        assert ("OTEL_TRACES_SAMPLER_ARG" in env) == name.endswith("/api"), name
