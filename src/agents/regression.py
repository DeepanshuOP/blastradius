"""Regression Suite Agent: impact analysis + regression suite -> test report.

Runs the tests the impact analysis put at risk (the selected scope) and,
optionally, the full suite as well. With both, the report shows the measurement
BR-Bench is about: of the tests that actually failed, how many did the impact
analysis predict (impact recall), and how much of the suite it skipped.

Python suites run under pytest with JUnit XML output. Any other suite runs from
a command template (``--runner-cmd 'mvn -q test -Dtest={tests}'``) and its JUnit
XML reports (``--junit-glob``). Every outcome is appended to
``history/test_outcomes.jsonl``, which the Impact Analysis Agent reads as failure
history next time.
"""

from __future__ import annotations

import glob
import json
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from src.agents import gitops
from src.agents.impact import ImpactAnalysis
from src.agents.testrun import (  # noqa: F401  (re-exported: every caller imports these names from here)
    PLUGIN_DIR, SuiteRun, TestResult, execution_order, junit_test_id, parse_junit, run_pytest,
)


def run_template(workdir: Path, template: str, tests: list[str] | None, junit_glob: str, label: str) -> SuiteRun:
    """Run a non-Python suite from a command template; read its JUnit XML."""
    cmd_str = template.replace("{tests}", ",".join(tests or [])) if tests else template.replace("-Dtest={tests}", "").replace("{tests}", "")
    started = time.perf_counter()
    proc = subprocess.run(cmd_str, cwd=workdir, shell=True, capture_output=True, text=True)
    wall = time.perf_counter() - started
    files = [Path(p) for p in sorted(glob.glob(str(workdir / junit_glob)))]
    return SuiteRun(label, [cmd_str], proc.returncode, round(wall, 3), parse_junit(files))


@dataclass
class RegressionReport:
    """What the agent hands back."""

    title: str
    commit: str
    verdict: str  # PASS | FAIL
    selected: dict
    full: dict | None
    impact_recall: str | None
    missed_failures: list[str]
    selection_ratio: str
    markdown_path: str
    json_path: str
    first_failure_position: int | None = None   # 1-based, in execution order (selected tests first, then the rest)
    first_failure_test: str | None = None
    ranker: str = "heuristic"
    timed_out: bool = False


class RegressionSuiteAgent:
    """Impact analysis + regression suite -> test report."""

    def run(self, impact: ImpactAnalysis, repo: Path | str, state_dir: Path | str | None = None, *,
            commit: str | None = None, full: bool = False, runner_cmd: str | None = None,
            junit_glob: str = "**/TEST-*.xml", python: str | None = None, on_test=None, single_pass: bool = False,
            timeout: float | None = None, case_order=None) -> RegressionReport:
        """Run the selected scope (and optionally the full suite) at ``commit``.

        Args:
            impact: The impact analysis whose tests form the selected scope.
            repo: The repository (its tests are the regression suite).
            state_dir: Agents' state directory.
            commit: Revision to test (default: the checked-out HEAD).
            full: Also run the full suite and measure impact recall.
            runner_cmd: Non-Python runner template with ``{tests}``.
            junit_glob: Where that runner writes JUnit XML.
            python: Interpreter for pytest (default: this one).
            on_test: Called with one dict per finished test (streaming; Python suites only).
            single_pass: Run the suite once, the impact files first, instead of the selected scope and then the
                whole suite. The selected results are the subset of that run in the at-risk files. Needs `full`.
            timeout: Seconds before a pytest process is killed.
            case_order: Optional zero-argument callable returning the Live Lab test-case rule (a dict, see
                `run_pytest(rule=...)`) or None; called just before the single pass starts.
        """
        repo = Path(repo).resolve()
        state = Path(state_dir) if state_dir else repo / ".blastradius"
        commit = gitops.head_sha(repo, commit or "HEAD")
        out = state / "reports" / f"regression-{commit[:12]}"
        out.mkdir(parents=True, exist_ok=True)
        # File-level selection for Python: every test in a file the impact analysis put at risk, so tests the
        # change itself added to those files are run too. Other runners get the individual test ids.
        # In the impact analysis's ranked order (E1 order when the model ranked them), so the likeliest
        # failures run first; ``first_failure_position`` below measures how early the first one surfaces.
        selected_targets = list(dict.fromkeys(t.file for t in impact.tests)) if not runner_cmd else [t.test_id for t in impact.tests]

        with gitops.worktree(repo, commit) as tree:
            if runner_cmd:
                sel = run_template(tree, runner_cmd, selected_targets, junit_glob, "selected")
                full_run = run_template(tree, runner_cmd, None, junit_glob, "full") if full else None
            elif single_pass and full:
                full_run = run_pytest(tree, None, out / "full.xml", "full", python, on_result=on_test,
                                      order_files=selected_targets, timeout=timeout,
                                      rule=case_order() if case_order else None)
                in_scope = [r for r in full_run.results if r.test_id.split("::")[0] in set(selected_targets)]
                sel = SuiteRun("selected", full_run.command, full_run.exit_code,
                               round(sum(r.duration_s for r in in_scope), 3), in_scope,
                               [t for t in full_run.order if t.split("::")[0] in set(selected_targets)])
            else:
                sel = run_pytest(tree, selected_targets, out / "selected.xml", "selected", python, on_result=on_test,
                                 timeout=timeout)
                full_run = run_pytest(tree, None, out / "full.xml", "full", python, on_result=on_test,
                                      timeout=timeout) if full else None

        missed: list[str] = []
        recall = None
        if full_run:
            actual = {r.test_id for r in full_run.failed}
            selected_ids = {r.test_id for r in sel.results}
            caught = actual & selected_ids
            missed = sorted(actual - caught)
            recall = f"{len(caught)}/{len(actual)}" if actual else "n/a (no failures)"
        n_sel = len(sel.results)
        total = len(full_run.results) if full_run else n_sel + len(impact.unaffected_tests)
        verdict = "FAIL" if sel.failed or (full_run and full_run.failed) or sel.exit_code not in (0, 5) else "PASS"

        order = list(sel.order or [r.test_id for r in sel.results])
        if full_run is not None:
            seen = set(order)
            order += [t for t in (full_run.order or [r.test_id for r in full_run.results]) if t not in seen]
        failed_ids = {r.test_id for r in sel.failed} | ({r.test_id for r in full_run.failed} if full_run else set())
        ff_pos = next((i for i, t in enumerate(order, 1) if t in failed_ids), None)
        ff_test = order[ff_pos - 1] if ff_pos else None

        hist = state / "history" / "test_outcomes.jsonl"
        hist.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with hist.open("a", encoding="utf-8") as fh:
            for r in (full_run or sel).results:
                fh.write(json.dumps({"ts": ts, "commit": commit, "test_id": r.test_id, "outcome": r.outcome,
                                     "message": r.message, "branch": impact.base_branch}) + "\n")

        md = self._markdown(impact, commit, verdict, sel, full_run, recall, missed, total)
        if ff_pos:
            md += (f"\n_Execution order ({impact.ranker} ranking first): the first failing test, `{ff_test}`, ran at "
                   f"position {ff_pos} of {len(order)}._\n")
        (out / "report.md").write_text(md, encoding="utf-8")
        report = RegressionReport(
            title=impact.title, commit=commit, verdict=verdict,
            selected={"counts": sel.counts(), "wall_s": sel.wall_s, "results": [asdict(r) for r in sel.results]},
            full={"counts": full_run.counts(), "wall_s": full_run.wall_s, "results": [asdict(r) for r in full_run.results]} if full_run else None,
            impact_recall=recall, missed_failures=missed, selection_ratio=f"{n_sel}/{total}",
            markdown_path=str(out / "report.md"), json_path=str(out / "report.json"),
            first_failure_position=ff_pos, first_failure_test=ff_test, ranker=impact.ranker,
            timed_out=bool((full_run and full_run.timed_out) or sel.timed_out),
        )
        (out / "report.json").write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
        return report

    @staticmethod
    def _markdown(impact: ImpactAnalysis, commit: str, verdict: str, sel: SuiteRun, full: SuiteRun | None,
                  recall: str | None, missed: list[str], total: int) -> str:
        c = sel.counts()
        L = [f"# Regression Test Report: {impact.title}", "",
             "| | |", "|---|---|",
             f"| Commit | `{commit[:12]}` |",
             f"| Verdict | **{verdict}** |",
             f"| Selected scope | {len(sel.results)} of {total} tests (the test files the impact analysis put at risk) |",
             f"| Selected run | {c['passed']} passed, {c['failed']} failed, {c['error']} errors, {c['skipped']} skipped in {sel.wall_s:.2f} s |"]
        if full:
            fc = full.counts()
            L += [f"| Full suite | {fc['passed']} passed, {fc['failed']} failed, {fc['error']} errors, {fc['skipped']} skipped in {full.wall_s:.2f} s |",
                  "| Impact recall | " + (f"{recall} of the failing tests were in the selected scope |" if not str(recall).startswith("n/a") else "no test failed, so there was nothing to miss |")]
        L += ["", "## Selected tests", "", "| Test | Outcome | Time (s) |", "|---|---|---:|"]
        L += [f"| `{r.test_id}` | {r.outcome} | {r.duration_s:.3f} |" for r in sel.results]
        failures = (full.failed if full else []) + [r for r in sel.failed if not full]
        if failures:
            L += ["", "## Failures", ""]
            L += [f"- `{r.test_id}`: {r.message or r.outcome}" + (" (**outside the impact scope**)" if r.test_id in missed else "") for r in failures]
        if missed:
            L += ["", "## Missed by the impact analysis", "",
                  f"{len(missed)} failing test(s) were outside the selected scope. Either the change touched code the "
                  "story did not call for (check the PR's out-of-scope files), or the dependency was invisible to static analysis."]
        L += ["", "_Generated by the BlastRadius Regression Suite Agent._", ""]
        return "\n".join(L)
