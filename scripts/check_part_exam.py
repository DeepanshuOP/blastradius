"""Third exam for `blastradius check`: how often does a part of the tests still find the break? (D-75)

It uses the 70 planted bugs of the first exam (`check_exam.py`; answer key `eval/seeded/tasks.jsonl`, only read). The rules
below were written, and committed, before the tool was run on any case. No model is involved anywhere.

Too little time. Every test of a project is slowed by the same pause, so that its whole suite takes 120 seconds on each side.
The check gets 60, half the plugin's 2 minutes. Comparing everything would need 240 seconds or more.

Five ways, each case in its own temporary clone with the change uncommitted:

* LATER: the project is known to be slow, so the most related tests run at once. This is what a person meets nearly always.
* LATER-ABC: the same time, but the test files in alphabetical order until time is up. What the order is compared with.
* FIRST: the whole suite is tried first, as in the first check of a project.
* FIRST-ABC: the same, and then in alphabetical order. In both, files where something already failed go first.
* LATER-FILLED: only for the bugs LATER misses. It goes on with tests that have no link to the change until time is up. Up to
  where LATER stops the two do the same, so a bug LATER finds counts as found here too.
* HARMLESS: as LATER, but the code has only its harmless edits.

Marks for a bug. "found": the verdict is NOT READY, and `broken` holds at least one test, only tests the bug really breaks,
and nothing is in `removed_or_skipped`. "missed": the verdict is COULD NOT CHECK, `part` says that fewer tests ran than there are,
and nothing is blamed. Everything else is "wrong", CHECKED and a crash included.
Mark for HARMLESS. "right": COULD NOT CHECK, every list empty, fewer tests ran than there are. Everything else is "wrong".

Which tests a bug breaks: the answer key, and for the 24 bugs of which it names only 20 tests, the list saved by the first exam
(`check_exam_second_score.jsonl`), whose number of tests equals the key's.

The wait is the time from starting the command to its answer.

What the score does not prove.

* These bugs are not new. docs/NEXT_LEVEL.md (P3) already compared orders by name and by shared words on the same 70, and
  that is known here. The rules were not changed to fit them, but they were not written in ignorance either.
* Four small projects (6 to 43 test files). Real slow projects have more files, and a few very slow tests, not an even pause.
* Small planted edits, each next to two or three harmless ones in other files. Real changes are larger.
* Eight cases run side by side, so a wait is a little longer than it would be alone.

    python scripts/check_part_exam.py --seeded DIR --out FILE [--jobs N] [--only TEXT ...] [--ways WAY ...]
    python scripts/check_part_exam.py --show FILE

A run that was cut off goes on where it stopped when it is started again with the same --out.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

from check_exam import KEY, KEY_PREFIX, ROOT, set_up, to_key

SUITE, WAIT = 120, 60
TESTS = {"click": 2287, "itsdangerous": 297, "markupsafe": 80, "shopcart": 15}       # what `pytest --collect-only` counts
WAYS = {"LATER": ("related", False), "LATER-ABC": ("alphabetical", False), "FIRST": ("related", False), "FIRST-ABC": ("alphabetical", False),
        "HARMLESS": ("related", False), "LATER-FILLED": ("related", True)}
LISTS = ("broken", "already_broken", "unreliable", "removed_or_skipped", "cannot_tell", "fixed", "passes_only_because_edited", "edit_cannot_tell")
PAUSE = """import os
from time import sleep

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    sleep(float(os.environ["EXAM_PAUSE"]))
"""
# The command itself, with the two settings that only this exam uses.
COMMAND = """import sys
from src.check import cli, runner
real = runner.Settings
runner.Settings = lambda *a: real(*a, order=sys.argv[1], fill=sys.argv[2] == "True")
sys.exit(cli.main(sys.argv[3:]))
"""


# ---- the rules -----------------------------------------------------------------------------------------------------
def score(way: str, breaks: set[str], answer: dict | None) -> tuple[str, str]:
    """The mark of one case, and why when it is wrong."""
    if not answer:
        return "wrong", "no answer in JSON"
    part = answer.get("part")
    partly = answer["verdict"] == "COULD_NOT_CHECK" and part and part["ran"] < part["of"]
    if way == "HARMLESS":
        listed = [k for k in LISTS if answer[k]]
        return ("right", "") if partly and not listed else ("wrong", f"{answer['verdict']}, {listed}")
    blamed = {to_key(c["id"]) for c in answer["broken"]}
    if answer["verdict"] == "NOT_READY" and blamed and blamed <= breaks and not answer["removed_or_skipped"]:
        return "found", ""
    if partly and not blamed and not answer["removed_or_skipped"]:
        return "missed", ""
    return "wrong", f"{answer['verdict']}, blamed without a reason: {sorted(blamed - breaks)[:3]}"


def broken_tests(tasks: list[dict]) -> dict[str, set[str]]:
    """The tests each bug breaks."""
    saved = {}
    for line in (ROOT / "scripts" / "check_exam_second_score.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["mode"] == "NEW":
            saved[row["task_id"]] = {to_key(i) for i in row["broken"]}
    found = {}
    for t in tasks:
        named = {x["test_id"].removeprefix(KEY_PREFIX) for x in t["failing_tests"]}
        found[t["task_id"]] = named if len(named) == t["n_failing"] else saved[t["task_id"]]
        assert len(found[t["task_id"]]) == t["n_failing"] and named <= found[t["task_id"]], t["task_id"]
    return found


# ---- one case ------------------------------------------------------------------------------------------------------
def one_case(seeded: Path, work: Path, task: dict, way: str, breaks: set[str]) -> dict:
    """Set up, ask, score and clean up."""
    folder = work / f"{task['task_id']}-{way}"
    (folder / "tmp").mkdir(parents=True)
    try:
        repo, python = set_up(seeded, folder, {**task, "pr_diff": task["distractor_patch"]} if way == "HARMLESS" else task, "NEW")
        (folder / "pause").mkdir()
        (folder / "pause" / "exam_pause.py").write_text(PAUSE)
        env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTEST_ADDOPTS")}
        env |= {"TMPDIR": str(folder / "tmp"), "PYTHONPATH": str(folder / "pause"), "PYTEST_ADDOPTS": "-p exam_pause",
                "EXAM_PAUSE": str(SUITE / TESTS[task["repo"]])}
        order, fill = WAYS[way]
        started = time.perf_counter()
        p = subprocess.run(["unshare", "--user", "--map-current-user", "--net", sys.executable, "-c", COMMAND, order, str(fill), "check", "--json",
                            "--python", python, "--total-timeout", str(WAIT), *([] if way.startswith("FIRST") else ["--related"])],
                           cwd=repo, capture_output=True, text=True, env=env)
        seconds = round(time.perf_counter() - started, 1)
        try:
            answer = json.loads(p.stdout)
        except ValueError:
            answer = None
        mark, why = score(way, breaks, answer)
        return {"task_id": task["task_id"], "repo": task["repo"], "way": way, "mark": mark, "why": why, "seconds": seconds,
                "verdict": answer and answer["verdict"], "part": answer and answer.get("part"), "reasons": answer and answer["reasons"],
                "n_failing": task["n_failing"], **{k: [c["id"] for c in answer[k]] if answer else None for k in LISTS},
                "progress": p.stderr.count("\n"), "stderr": "" if answer else p.stderr[-2000:]}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ---- the exam ------------------------------------------------------------------------------------------------------
def table(rows: list[dict]) -> str:
    """Marks and waits by project and way."""
    lines = [f"{'project':<14}{'way':<14}{'cases':>6}{'found':>7}{'missed':>8}{'right':>7}{'wrong':>7}{'usual wait s':>14}{'longest s':>11}{'tests run':>11}"]
    for repo in [*TESTS, "all"]:
        for way in WAYS:
            some = [r for r in rows if repo in (r["repo"], "all") and r["way"] == way]
            if some:
                n = [sum(r["mark"] == m for r in some) for m in ("found", "missed", "right", "wrong")]
                share = statistics.median(r["part"]["ran"] / r["part"]["of"] if r["part"] and r["part"]["of"] else 1 for r in some)
                t = [r["seconds"] for r in some]
                lines.append(f"{repo:<14}{way:<14}{len(some):>6}{n[0]:>7}{n[1]:>8}{n[2]:>7}{n[3]:>7}{statistics.median(t):>14.1f}{max(t):>11.1f}{share:>11.0%}")
    later = {r["task_id"]: r for r in rows if r["way"] == "LATER"}
    filled = {r["task_id"]: r for r in rows if r["way"] == "LATER-FILLED"}
    if filled:
        both = [filled.get(k, r) for k, r in later.items()]
        lines += ["", f"Filling the time as well: {sum(r['mark'] == 'found' for r in both)} of {len(both)} found, "
                      f"usual wait {statistics.median(r['seconds'] for r in both):.1f} s when a bug is there"]
    lines.append(f"CHECKED although something was broken or not run: {sum(r['verdict'] == 'CHECKED' for r in rows)}")
    return "\n".join(lines)


def main() -> int:
    """Run the exam, one line of results per case."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--show", type=Path, help="only print the table of this result file")
    parser.add_argument("--seeded", type=Path, help="folder with the prepared repos/ and venvs/ (only read)")
    parser.add_argument("--out", type=Path, help="JSON Lines file to create or go on with")
    parser.add_argument("--jobs", type=int, default=8, help="cases side by side; the paused tests mostly sleep")
    parser.add_argument("--only", nargs="+", default=[""], help="only bugs whose id starts with one of these")
    parser.add_argument("--ways", nargs="+", choices=list(WAYS), default=list(WAYS))
    args = parser.parse_args()
    if args.show:
        print(table([json.loads(line) for line in args.show.read_text(encoding="utf-8").splitlines()]))
        return 0
    tasks = [t for line in KEY.read_text(encoding="utf-8").splitlines() if (t := json.loads(line))["task_id"].startswith(tuple(args.only))]
    breaks, lock = broken_tests(tasks), Lock()
    rows = []
    for line in args.out.read_text(encoding="utf-8").splitlines() if args.out.exists() else ():
        rows.append(json.loads(line))
    with args.out.open("a", encoding="utf-8") as out, tempfile.TemporaryDirectory(prefix="part-exam-") as work, ThreadPoolExecutor(args.jobs) as pool:
        def work_on(task: dict, way: str) -> None:
            row = one_case(args.seeded.resolve(), Path(work).resolve(), task, way, breaks[task["task_id"]])
            with lock:
                rows.append(row)
                out.write(json.dumps(row) + "\n")
                out.flush()
                print(f"{len(rows):>4} {row['task_id']:<30} {way:<13} {row['mark']:<7}{row['seconds']:>6}s  {row['why'][:120]}", flush=True)

        done = {(r["task_id"], r["way"]) for r in rows}
        list(pool.map(lambda c: work_on(*c), [(t, w) for w in args.ways if w != "LATER-FILLED" for t in tasks if (t["task_id"], w) not in done]))
        missed = {r["task_id"] for r in rows if r["way"] == "LATER" and r["mark"] != "found"}
        if "LATER-FILLED" in args.ways:
            list(pool.map(lambda t: work_on(t, "LATER-FILLED"), [t for t in tasks if t["task_id"] in missed and (t["task_id"], "LATER-FILLED") not in done]))
    print("\n" + table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
