"""Scraper repair benchmark: build a broken workspace, run an agent, grade it.

    python -m benchmarks.scraper_repair.bench build
    python -m benchmarks.scraper_repair.bench validate            # free, no model
    python -m benchmarks.scraper_repair.bench prepare ut-year-tables DIR
    python -m benchmarks.scraper_repair.bench grade ut-year-tables DIR
    python -m benchmarks.scraper_repair.bench run --model M --max-usd N [--runs 3]

See README.md for how tasks are built and what the grades mean.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).parent
REPO = HERE.parents[1]
TASKS_DIR = HERE / "tasks"
IMAGE = "warn-repair-bench"
MAX_CAPTURE = 1_000_000  # bytes of output kept from one command

# What the agent gets from the broken commit. Everything else (docs, CLAUDE.md,
# git history) stays out.
WORKSPACE_PATHS = ("warn_v2", "tests", "pyproject.toml")
# Tests that must keep passing: every state's parser test, plus the shared code.
REGRESSION_GLOBS = ("test_??.py", "test_helpers_*.py", "test_validate.py", "test_contract.py")


@dataclass(frozen=True)
class Task:
    id: str
    state: str
    fix_commit: str  # full SHA; the workspace is its parent
    fixed_on: str  # date the real fix was merged (public since then)
    clock: str  # the date the sandbox believes it is
    kind: str
    # incident file name -> repo path at fix_commit ("parent:<path>" for a file
    # the fix deleted)
    incident: dict[str, str]
    # URL -> incident file name; empty when the bug is in parse() alone
    responses: dict[str, str] = field(default_factory=dict)
    # Regression tests that fail without a network or fail with our own fix too.
    regression_exclude: tuple[str, ...] = ()
    regression_count: int = 0

    @property
    def dir(self) -> Path:
        return TASKS_DIR / self.id

    @property
    def issue(self) -> str:
        return (self.dir / "issue.md").read_text()


def load_task(task_id: str) -> Task:
    raw = json.loads((TASKS_DIR / task_id / "task.json").read_text())
    raw["regression_exclude"] = tuple(raw.get("regression_exclude", ()))
    return Task(id=task_id, **raw)


def all_task_ids() -> list[str]:
    return sorted(p.parent.name for p in TASKS_DIR.glob("*/task.json"))


# --- workspaces -------------------------------------------------------------


def _git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True).stdout


def _extract(rev: str, paths: tuple[str, ...], dest: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(_git("archive", rev, *paths))) as tar:
        tar.extractall(dest, filter="data")


def write_incident(task: Task, folder: Path) -> None:
    folder.mkdir()
    for name, path in task.incident.items():
        rev = f"{task.fix_commit}^" if path.startswith("parent:") else task.fix_commit
        (folder / name).write_bytes(_git("show", f"{rev}:{path.removeprefix('parent:')}"))
    # Small pages written for the benchmark live in the task folder itself.
    for extra in (task.dir / "incident").glob("*"):
        shutil.copy(extra, folder / extra.name)
    if task.responses:
        (folder / "responses.json").write_text(json.dumps(task.responses, indent=2) + "\n")
        shutil.copy(HERE / "replay.py", folder / "replay.py")


def prepare(task: Task, dest: Path) -> None:
    """The broken repo as it was, plus the state's new files under incident/."""
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise SystemExit(f"{dest} is not empty")
    _extract(f"{task.fix_commit}^", WORKSPACE_PATHS, dest)
    write_incident(task, dest / "incident")


def _source_files(root: Path) -> Iterator[Path]:
    """Regular .py files under root/warn_v2. Symlinks are never followed."""
    top = root / "warn_v2"
    if top.is_symlink():  # os.walk follows the top folder even with followlinks=False
        return
    for folder, dirs, files in os.walk(top, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(folder) / d).is_symlink()]
        for name in files:
            path = Path(folder) / name
            if name.endswith(".py") and not path.is_symlink():
                yield path


def overlay_source(src: Path, dest: Path) -> None:
    """Replace dest's warn_v2 Python code with src's; fixtures and tests stay."""
    for path in list(_source_files(dest)):
        path.unlink()
    for path in _source_files(src):
        target = dest / path.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


# --- sandbox ----------------------------------------------------------------


class Sandbox:
    """One container: no network, no capabilities, only the workspace mounted."""

    def __init__(self, workspace: Path, clock: str) -> None:
        self.name = f"repair-bench-{uuid.uuid4().hex[:12]}"
        self.args = [
            "docker", "run", "--detach", "--rm", "--init", "--name", self.name,
            "--network", "none", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:size=512m",
            "--memory", "4g", "--cpus", "2", "--pids-limit", "512",
            "--ulimit", "fsize=1000000000",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--volume", f"{workspace.resolve()}:/work",
            "--env", "LD_PRELOAD=/usr/local/lib/libfaketime.so.1",
            "--env", f"FAKETIME=@{clock} 12:00:00",
            "--env", "DONT_FAKE_MONOTONIC=1",
            IMAGE, "sleep", "infinity",
        ]

    def __enter__(self) -> Sandbox:
        subprocess.run(self.args, check=True, capture_output=True)
        return self

    def __exit__(self, *_exc: object) -> None:
        subprocess.run(["docker", "kill", self.name], capture_output=True)

    def bash(self, command: str, timeout: int = 120) -> tuple[int, str]:
        """Run one command in /work. Returns (exit code, stdout+stderr)."""
        # Output is cut inside the container, so a runaway command can't fill the
        # host's memory. The host timeout covers background processes that keep
        # the output open after the shell has exited.
        script = (
            f'timeout -k 5 "$1" bash -c "$2" 2>&1 | head -c {MAX_CAPTURE}; '
            "exit ${PIPESTATUS[0]}"
        )
        try:
            done = subprocess.run(
                ["docker", "exec", self.name, "bash", "-c", script, "_", str(timeout), command],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout + 10,
            )
            code, raw = done.returncode, done.stdout
        except subprocess.TimeoutExpired as e:
            code, raw = 124, e.stdout or b""
        output = raw.decode(errors="replace")
        if code == 124:
            output += f"\n[stopped after {timeout}s]"
        elif code == 137:
            output += "\n[killed: out of time or memory]"
        return code, output


# --- grading ----------------------------------------------------------------


def read_junit(path: Path) -> dict[str, bool]:
    """Test id -> passed. Skipped tests are left out."""
    results: dict[str, bool] = {}
    for case in ET.parse(path).iter("testcase"):
        if case.find("skipped") is not None:
            continue
        name = f"{case.get('classname')}::{case.get('name')}"
        results[name] = case.find("failure") is None and case.find("error") is None
    return results


@dataclass
class Grade:
    hidden: dict[str, bool]
    regressions: list[str]
    regression_total: int
    error: str = ""

    @property
    def resolved(self) -> bool:
        return (
            not self.error and bool(self.hidden)
            and all(self.hidden.values()) and not self.regressions
        )

    def as_dict(self) -> dict:
        return {
            "resolved": self.resolved,
            "hidden_passed": sum(self.hidden.values()),
            "hidden_total": len(self.hidden),
            "hidden": self.hidden,
            "regressions": self.regressions,
            "regression_total": self.regression_total,
            "error": self.error,
        }


@contextmanager
def _grading_tree(task: Task, source: Path) -> Iterator[Path]:
    """A clean broken tree with only the candidate's warn_v2 code laid over it."""
    with tempfile.TemporaryDirectory(prefix="repair-grade-") as tmp:
        tree = Path(tmp)
        _extract(f"{task.fix_commit}^", WORKSPACE_PATHS, tree)
        overlay_source(source, tree)
        hidden = tree / "hidden"
        write_incident(task, hidden)
        shutil.copy(HERE / "replay.py", hidden / "replay.py")
        shutil.copy(task.dir / "test_hidden.py", hidden / "test_hidden.py")
        (hidden / "__init__.py").touch()
        yield tree


def grade(task: Task, source: Path) -> Grade:
    """Grade the warn_v2 code in ``source``. Its tests and fixtures are ignored."""
    with _grading_tree(task, source) as tree, Sandbox(tree, task.clock) as box:
        pytest = "python -m pytest -p no:cacheprovider --continue-on-collection-errors -q"
        _, hidden_log = box.bash(f"{pytest} hidden --junitxml=hidden.xml", 300)
        files = " ".join(f"tests/{g}" for g in REGRESSION_GLOBS)
        _, regression_log = box.bash(f"{pytest} -n 2 {files} --junitxml=regression.xml", 600)
        try:
            hidden = read_junit(tree / "hidden.xml")
            regression = read_junit(tree / "regression.xml")
        except (OSError, ET.ParseError) as e:
            tail = (hidden_log + regression_log)[-2000:]
            return Grade({}, [], 0, error=f"no test report ({e}): {tail}")
    exclude = set(task.regression_exclude)
    checked = {k: v for k, v in regression.items() if k not in exclude}
    broken = sorted(k for k, ok in checked.items() if not ok)
    result = Grade(hidden, broken, len(checked))
    if len(checked) < task.regression_count:
        result.error = f"only {len(checked)} of {task.regression_count} regression tests ran"
    return result


def grade_commit(task: Task, rev: str) -> Grade:
    """Grade the repo's own code at ``rev``."""
    with tempfile.TemporaryDirectory(prefix="repair-ref-") as tmp:
        _extract(rev, ("warn_v2",), Path(tmp))
        return grade(task, Path(tmp))


def validate(task: Task, broken: Grade, fixed: Grade) -> dict:
    """Prove the task is sound: broken code fails every hidden test, our fix passes."""
    problems = [f"hidden test passes on broken code: {k}" for k, ok in broken.hidden.items() if ok]
    problems += [f"hidden test fails on our fix: {k}" for k, ok in fixed.hidden.items() if not ok]
    problems += [f"regression test fails on broken code: {k}" for k in broken.regressions]
    problems += [f"regression test fails on our fix: {k}" for k in fixed.regressions]
    problems += [g.error for g in (broken, fixed) if g.error]
    if not fixed.hidden:
        problems.append("no hidden tests ran")
    if fixed.regression_total != task.regression_count:
        problems.append(
            f"regression_count is {task.regression_count}, {fixed.regression_total} ran"
        )
    return {"task": task.id, "ok": not problems, "hidden": len(fixed.hidden),
            "regression": fixed.regression_total, "problems": problems}


# --- command line -----------------------------------------------------------


def patch(task: Task, workspace: Path) -> str:
    """The attempt as a diff against the broken code."""
    with tempfile.TemporaryDirectory(prefix="repair-diff-") as tmp:
        _extract(f"{task.fix_commit}^", ("warn_v2", "tests"), Path(tmp, "a"))
        shutil.copytree(workspace, Path(tmp, "b"), symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__", ".*_cache", "incident",
                                                      "pyproject.toml"))
        done = subprocess.run(["git", "diff", "--no-index", "--no-prefix", "a", "b"],
                              cwd=tmp, capture_output=True)
    return done.stdout.decode(errors="replace")


def _cmd_run(args: argparse.Namespace) -> int:
    from benchmarks.scraper_repair import agent

    tasks = [load_task(t) for t in args.tasks or all_task_ids()]
    out = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    budget = agent.Budget(args.max_usd)
    for n in range(1, args.runs + 1):
        for task in tasks:
            if budget.left <= 0:
                print(f"budget of ${args.max_usd:.2f} is used up; stopping")
                return 1
            folder = out / args.model / task.id / f"run{n}"
            workspace = folder / "workspace"
            prepare(task, workspace)
            with Sandbox(workspace, task.clock) as box:
                result = agent.solve(task, box, args.model, args.effort, budget)
            result["grade"] = grade(task, workspace).as_dict()
            (folder / "fix.patch").write_text(patch(task, workspace))
            (folder / "result.json").write_text(json.dumps(result, indent=2, default=str) + "\n")
            print(f"{task.id} run{n}: resolved={result['grade']['resolved']} "
                  f"stop={result['stop']} turns={result['turns']} "
                  f"${result['usd']:.3f} {result['seconds']:.0f}s", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build", help="build the sandbox image")
    sub.add_parser("list", help="list tasks")
    p = sub.add_parser("validate", help="check tasks against broken and fixed code (free)")
    p.add_argument("tasks", nargs="*")
    p.add_argument("--jobs", type=int, default=5, help="sandboxes at once, 2 CPUs each")
    for name in ("prepare", "grade"):
        p = sub.add_parser(name)
        p.add_argument("task")
        p.add_argument("dir", type=Path)
    p = sub.add_parser("run", help="let a model attempt the tasks (PAID)")
    p.add_argument("tasks", nargs="*")
    p.add_argument("--model", required=True)
    p.add_argument("--effort", default="medium")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--max-usd", type=float, required=True, help="stop once this much is spent")
    p.add_argument("--out", default=str(HERE / "runs"))
    args = parser.parse_args(argv)

    if args.cmd == "build":
        return subprocess.run(
            ["docker", "build", "-t", IMAGE, "-f", str(HERE / "Dockerfile"), str(REPO)]
        ).returncode
    if args.cmd == "list":
        for t in map(load_task, all_task_ids()):
            print(f"{t.id:28} {t.state}  {t.fixed_on}  {t.kind}")
        return 0
    if args.cmd == "validate":
        tasks = [load_task(t) for t in args.tasks or all_task_ids()]
        revs = [(t, rev) for t in tasks for rev in (f"{t.fix_commit}^", t.fix_commit)]
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            grades = list(pool.map(lambda job: grade_commit(*job), revs))
        reports = [validate(t, *grades[2 * i : 2 * i + 2]) for i, t in enumerate(tasks)]
        for r in reports:
            print(f"{'ok  ' if r['ok'] else 'FAIL'} {r['task']:28} "
                  f"hidden={r['hidden']} regression={r['regression']}")
            for problem in r["problems"]:
                print(f"       {problem}")
        return 0 if all(r["ok"] for r in reports) else 1
    if args.cmd == "prepare":
        prepare(load_task(args.task), args.dir)
        print(load_task(args.task).issue)
        return 0
    if args.cmd == "grade":
        result = grade(load_task(args.task), args.dir)
        print(json.dumps(result.as_dict(), indent=2))
        return 0 if result.resolved else 1
    return _cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
