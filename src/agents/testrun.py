"""Run a pytest suite and read its results (standard library only).

Shared by the Regression Suite Agent, the PR bot, the Live Lab and ``blastradius check`` (D-72). It lives apart from
``src/agents/regression.py`` because importing that module also imports the impact analysis, and with it networkx.
``regression.py`` re-exports every name defined here, so ``from src.agents.regression import run_pytest`` still works.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class TestResult:
    """One test's outcome."""

    test_id: str
    outcome: str  # passed | failed | error | skipped
    duration_s: float
    message: str = ""


@dataclass
class SuiteRun:
    """One pytest/runner invocation. ``order`` is the execution order of the test ids."""

    label: str
    command: list[str]
    exit_code: int
    wall_s: float
    results: list[TestResult] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    timed_out: bool = False

    @property
    def failed(self) -> list[TestResult]:
        """Failed or errored tests."""
        return [r for r in self.results if r.outcome in ("failed", "error")]

    def counts(self) -> dict[str, int]:
        """Outcome counts."""
        out = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
        for r in self.results:
            out[r.outcome] = out.get(r.outcome, 0) + 1
        out["total"] = len(self.results)
        return out


def junit_test_id(file: str | None, cls: str, name: str) -> str:
    """The id `parse_junit` gives a test case (also used for results streamed by the Live Lab plugin)."""
    if file and file.endswith(".py"):
        module = file[:-3].replace("/", ".")
        owner = cls[len(module) + 1:] if cls.startswith(module + ".") else ""
        return f"{file}::{owner}::{name}" if owner else f"{file}::{name}"
    return f"{cls.split('.')[-1]}#{name}" if cls else name


def parse_junit(paths: list[Path], sort: bool = True) -> list[TestResult]:
    """Parse JUnit XML files into results; ids are pytest node ids for Python files.

    ``sort=False`` keeps the XML order, which for pytest is the execution order.
    """
    results: list[TestResult] = []
    for path in paths:
        root = ET.parse(path).getroot()
        for case in root.iter("testcase"):
            name = case.get("name", "")
            cls = case.get("classname", "")
            file = case.get("file")
            tid = junit_test_id(file, cls, name)
            outcome, message = "passed", ""
            for tag in ("failure", "error", "skipped"):
                el = case.find(tag)
                if el is not None:
                    outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
                    message = (el.get("message") or (el.text or "")).strip().splitlines()[0][:300] if (el.get("message") or el.text) else ""
                    break
            results.append(TestResult(tid, outcome, round(float(case.get("time", 0) or 0), 4), message))
    return sorted(results, key=lambda r: r.test_id) if sort else results


def execution_order(paths: list[Path]) -> list[str]:
    """Test ids in the order they appear in the JUnit XML (xunit1: execution order)."""
    return [r.test_id for r in parse_junit(paths, sort=False)]


PLUGIN_DIR = Path(__file__).resolve().parents[1] / "lab" / "plugin"


def pytest_command(python: str | None = None) -> list[str]:
    """The start of every pytest command line (default interpreter: this one)."""
    return [python or sys.executable, "-m", "pytest", "-q"]


def import_paths(workdir: Path) -> list[str]:
    """Folders of ``workdir`` its tests import code from: the folder itself and, in a ``src/`` layout, ``src/``."""
    return [str(workdir)] + ([str(workdir / "src")] if (workdir / "src").is_dir() else [])


def run_pytest(workdir: Path, test_ids: list[str] | None, out_xml: Path, label: str, python: str | None = None, *,
               on_result=None, order_files: list[str] | None = None, timeout: float | None = None,
               rule: dict | None = None) -> SuiteRun:
    """Run pytest in ``workdir`` (all tests when ``test_ids`` is None).

    Args:
        workdir: Working tree.
        test_ids: Node ids or files to run; None runs everything.
        out_xml: JUnit XML path.
        label: Name of the run.
        python: Interpreter (default: this one).
        on_result: Optional callable receiving one dict per finished test while the suite runs (`id`, `outcome`,
            `duration_s`, `message`, `index`, `t`); selects the streaming path, which loads the Live Lab plugin.
        order_files: Optional repo-relative test files that must run first, in this order (needs the plugin).
        timeout: Seconds before the process is killed; the run is then marked `timed_out` and keeps what finished.
        rule: Optional test-case order for the Live Lab plugin (`src/lab/plugin/br_order.py`); replaces `order_files`.
    """
    cmd = [*pytest_command(python), "-p", "no:cacheprovider",
           "-o", "junit_family=xunit1", f"--junitxml={out_xml}"]
    if test_ids is not None:
        if not test_ids:
            return SuiteRun(label, cmd, 0, 0.0, [])
        cmd += test_ids
    started = time.perf_counter()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    # Import the code of THIS worktree, not an editable install of another checkout (a `src/` layout installed with
    # `pip install -e` would otherwise run the tests against the checkout the install points at).
    paths = import_paths(workdir)
    if on_result is None and order_files is None and timeout is None and rule is None:
        env["PYTHONPATH"] = os.pathsep.join(paths + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
        proc = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, env=env)
        wall = time.perf_counter() - started
        results = parse_junit([out_xml]) if out_xml.exists() else []
        order = execution_order([out_xml]) if out_xml.exists() else []
        return SuiteRun(label, cmd, proc.returncode, round(wall, 3), results, order)
    return _run_pytest_streaming(workdir, cmd, env, paths, out_xml, label, on_result, order_files, timeout, started, rule)


def _run_pytest_streaming(workdir: Path, cmd: list[str], env: dict, paths: list[str], out_xml: Path, label: str,
                          on_result, order_files: list[str] | None, timeout: float | None, started: float,
                          rule: dict | None = None) -> SuiteRun:
    import json as _json
    import tempfile
    import threading

    r_fd, w_fd = os.pipe()
    env["PYTHONPATH"] = os.pathsep.join([str(PLUGIN_DIR), *paths] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    env["BR_LAB_FD"] = str(w_fd)
    if rule:
        env["BR_LAB_RULE"] = _json.dumps(rule)
    elif order_files:
        env["BR_LAB_ORDER"] = _json.dumps(order_files)
    cmd = [*cmd[:3], "-p", "br_lab_plugin", *cmd[3:]]
    streamed: list[TestResult] = []
    n_collected: int | None = None             # the plugin reports how many items pytest collected, before the first result
    with tempfile.TemporaryFile() as sink:
        proc = subprocess.Popen(cmd, cwd=workdir, env=env, stdout=sink, stderr=subprocess.STDOUT, pass_fds=[w_fd])
        os.close(w_fd)
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout, _kill) if timeout else None
        if timer:
            timer.start()
        try:
            with os.fdopen(r_fd, "r", encoding="utf-8") as rf:
                for line in rf:
                    try:
                        ev = _json.loads(line)
                    except ValueError:
                        continue
                    if ev.get("k") == "collected":
                        n_collected = int(ev.get("n") or 0) or None
                        continue
                    if ev.get("k") != "result":
                        continue
                    tid = junit_test_id(ev.get("file"), ev.get("classname", ""), ev.get("name", ""))
                    res = TestResult(tid, ev["outcome"], round(float(ev["duration"]), 4), ev.get("message", ""))
                    streamed.append(res)
                    if on_result:
                        on_result({"id": tid, "nodeid": ev.get("nodeid", ""), "outcome": res.outcome,
                                   "duration_s": res.duration_s, "message": res.message, "index": len(streamed),
                                   "t": ev.get("t"), "of": n_collected})
            proc.wait()
        finally:
            if timer:
                timer.cancel()
    wall = time.perf_counter() - started
    if out_xml.exists() and not timed_out.is_set():
        results = parse_junit([out_xml])
        order = execution_order([out_xml])
    else:                                    # killed before pytest wrote its XML: what finished is what we have
        results = sorted(streamed, key=lambda r: r.test_id)
        order = [r.test_id for r in streamed]
    return SuiteRun(label, cmd, proc.returncode if proc.returncode is not None else -9, round(wall, 3), results, order,
                    timed_out.is_set())
