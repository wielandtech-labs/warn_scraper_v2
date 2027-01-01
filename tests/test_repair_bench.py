"""The repair benchmark's own logic: cost, grading input, and the agent loop."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from benchmarks.scraper_repair import agent, bench
from benchmarks.scraper_repair.replay import replay


def _usage(inp: int = 0, write: int = 0, read: int = 0, out: int = 0) -> SimpleNamespace:
    return SimpleNamespace(input_tokens=inp, cache_creation_input_tokens=write,
                           cache_read_input_tokens=read, output_tokens=out)


def test_cost_counts_each_kind_of_token() -> None:
    million = 1_000_000
    usage = _usage(million, million, million, million)
    assert agent.cost("claude-opus-5-6", usage) == pytest.approx(4 + 5 + 0.20 + 20)


def test_cost_uses_haiku_long_prompt_price_over_100k() -> None:
    assert agent.cost("claude-haiku-5-5", _usage(read=100_000)) == pytest.approx(0.001)
    assert agent.cost("claude-haiku-5-5", _usage(read=100_001)) == pytest.approx(0.005, rel=1e-3)


@pytest.mark.parametrize("task_id", bench.all_task_ids())
def test_tasks_load_and_never_name_the_fix(task_id: str) -> None:
    task = bench.load_task(task_id)
    assert (task.dir / "test_hidden.py").exists()
    assert task.regression_count > 0
    assert task.fix_commit[:7] not in task.issue
    assert task.issue.split(":")[0].split(",")[0] in {
        "VALIDATE", "FETCH_FAILED", "PARSE_RAISED", "SILENT", "CHECK"
    }
    extras = {p.name for p in (task.dir / "incident").glob("*")}
    assert set(task.responses.values()) <= set(task.incident) | extras


def test_overlay_takes_only_regular_python_files(tmp_path: Path) -> None:
    src, dest = tmp_path / "src", tmp_path / "dest"
    for root in (src, dest):
        (root / "warn_v2").mkdir(parents=True)
    (dest / "warn_v2" / "deleted.py").write_text("old")
    (dest / "warn_v2" / "sample.csv").write_text("kept")
    (src / "warn_v2" / "new.py").write_text("new")
    (src / "warn_v2" / "sample.csv").write_text("tampered")
    (src / "warn_v2" / "link.py").symlink_to("/etc/passwd")
    bench.overlay_source(src, dest)
    found = {p.name: p.read_text() for p in (dest / "warn_v2").iterdir()}
    assert found == {"new.py": "new", "sample.csv": "kept"}


def test_overlay_ignores_a_linked_source_folder(tmp_path: Path) -> None:
    outside, src, dest = tmp_path / "outside", tmp_path / "src", tmp_path / "dest"
    for folder in (outside, src, dest / "warn_v2"):
        folder.mkdir(parents=True)
    (outside / "private.py").write_text("x")
    (src / "warn_v2").symlink_to(outside)
    bench.overlay_source(src, dest)
    assert list((dest / "warn_v2").iterdir()) == []


def test_grade_needs_hidden_tests_and_no_regressions() -> None:
    assert bench.Grade({"a": True}, [], 1).resolved
    assert not bench.Grade({}, [], 1).resolved
    assert not bench.Grade({"a": True, "b": False}, [], 1).resolved
    assert not bench.Grade({"a": True}, ["t"], 1).resolved
    assert not bench.Grade({"a": True}, [], 1, error="x").resolved


def test_replay_serves_saved_pages_and_404s_the_rest() -> None:
    with replay({"https://example.com/a b.pdf": b"pdf"}) as requested:
        assert httpx.get("https://example.com/a%20b.pdf").content == b"pdf"
        assert httpx.get("https://example.com/other").status_code == 404
    assert requested == ["https://example.com/a%20b.pdf", "https://example.com/other"]


def test_replay_matches_addresses_however_they_are_written() -> None:
    pages = {
        "https://example.com/list?County=Hood River&page=1": b"exact",
        "https://example.com/list*": b"any",
    }
    with replay(pages):
        assert httpx.get("https://example.com/list?page=1&County=Hood+River").content == b"exact"
        assert httpx.get("https://example.com/list?page=2").content == b"any"
        assert httpx.get("https://example.com/other").status_code == 404


def test_incident_can_use_a_file_the_fix_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(bench, "_git", lambda *a: asked.append(a[-1]) or b"x")
    task = bench.Task("none", "XX", "abc", "", "", "", {"new": "a.csv", "old": "parent:b.csv"})
    bench.write_incident(task, tmp_path / "incident")
    assert asked == ["abc:a.csv", "abc^:b.csv"]


class _Block(SimpleNamespace):
    def model_dump(self, **_kw: object) -> dict:
        return dict(vars(self))


class _Client:
    """Replies with a fixed list of (stop_reason, blocks) and records requests."""

    def __init__(self, replies: list[tuple[str, list[_Block]]]) -> None:
        self.replies = replies
        self.seen: list[int] = []
        self.messages = self

    def stream(self, **kwargs: object) -> _Client:
        self.seen.append(len(kwargs["messages"]))  # type: ignore[arg-type]
        return self

    def __enter__(self) -> _Client:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def get_final_message(self) -> SimpleNamespace:
        stop, content = self.replies.pop(0)
        return SimpleNamespace(stop_reason=stop, content=content, usage=_usage(out=50_000))


class _Box:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def bash(self, command: str) -> tuple[int, str]:
        self.commands.append(command)
        return 0, "x" * 50_000


def _call(command: str) -> tuple[str, list[_Block]]:
    return "tool_use", [_Block(type="tool_use", id="t1", name="bash", input={"command": command})]


_TASK = SimpleNamespace(id="t", issue="broken")


def test_agent_runs_commands_until_the_model_stops() -> None:
    client = _Client([_call("ls"), ("end_turn", [_Block(type="text", text="done")])])
    box, budget = _Box(), agent.Budget(10)
    result = agent.solve(_TASK, box, "claude-opus-5-6", "medium", budget, client)
    assert box.commands == ["ls"]
    assert (result["stop"], result["turns"]) == ("end_turn", 2)
    assert result["usd"] == budget.spent == pytest.approx(2.0)
    assert len(result["messages"][2]["content"][0]["content"]) < 21_000
    json.dumps(result)


def test_agent_stops_at_the_budget() -> None:
    client = _Client([_call("ls")] * 5)
    result = agent.solve(_TASK, _Box(), "claude-opus-5-6", "medium", agent.Budget(1.5), client)
    assert (result["stop"], result["turns"]) == ("budget", 2)


def test_agent_does_not_run_calls_from_a_cut_off_reply() -> None:
    _, blocks = _call("rm -rf /work")
    box = _Box()
    result = agent.solve(_TASK, box, "claude-opus-5-6", "medium", agent.Budget(9),
                         _Client([("max_tokens", blocks)]))
    assert result["stop"] == "max_tokens"
    assert box.commands == []


def test_agent_refuses_a_model_without_a_price() -> None:
    with pytest.raises(SystemExit):
        agent.solve(_TASK, _Box(), "other", "medium", agent.Budget(1), _Client([]))


def test_sandbox_has_no_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = bench.Sandbox(tmp_path, "2026-01-01").args
    assert args[args.index("--network") + 1] == "none"
    assert args.count("--volume") == 1
    assert subprocess.list2cmdline(args).count(str(tmp_path)) == 1
