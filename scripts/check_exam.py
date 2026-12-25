"""Exam for `blastradius check`: 70 planted bugs whose failing tests are already known, each asked two ways.

The answer key is `eval/seeded/tasks.jsonl`, worked out earlier by `src/eval/seeded/build.py`, which shares no code with
the command. This script reads it and never writes it. The rules below were written before the first run.

Two questions per bug, each in its own temporary clone:

* NEW: the bug and its harmless edits (`pr_diff`) are uncommitted.
  Correct: the verdict is NOT READY, the number of BROKEN tests equals `n_failing`, every test in `failing_tests` is
  among them, and nothing is ALREADY BROKEN.
* OLD: the bug (`mutant_patch`) is committed, only the harmless edits (`distractor_patch`) are uncommitted.
  Correct: nothing is BROKEN, the number of ALREADY BROKEN tests equals `n_failing`, and every test in `failing_tests`
  is among them.

COULD NOT CHECK is counted on its own: not correct, and not a wrong answer. Everything else, a crash or an output that
is not JSON included, is wrong. `failing_tests` lists at most 20 tests, so above 20 only the count covers the rest.

Test ids. The command prints pytest's node id, the key has JUnit's `classname::name`. `to_key` turns the first into the
second the way pytest's own JUnit writer does. The key's shopcart ids carry an extra `data.seeded.repos.shopcart.`,
because those suites were run from inside this repository; `KEY_PREFIX` is cut off the key's ids and nothing else is.

Setup. A clone of the prepared project (`data/seeded/repos`) at the pinned commit, with the built files git ignores
(markupsafe's compiled module), and a copy of its prepared environment (`data/seeded/venvs`) whose editable install
points at the clone, as a user's would. The command runs as a user would run it, with its default limits. One run of this
script takes its cases one after another. Several runs with different --only may go side by side, but only after the pilot
gave the same marks and the same tests both ways. Each check runs without a network (`unshare --net`). No model is
involved anywhere.

What a full score does not prove.

* The bugs are small planted edits in one place, in four small Python projects, not mistakes people made.
* Nothing else was failing beforehand, and no test was unreliable, removed or unclear, so those answers were not tried.
* A harmless change alone, on code without any bug, was not tried either.
* For the 24 bugs with more than 20 failing tests the key names only 20; for the others only the count was compared.
* Not tried: macOS, a real Python 3.8, large projects, and tests that need a database, a service or the network.

The first score is in check_exam_first_score.txt and .jsonl; its header names the commit it tested.

    python scripts/check_exam.py --seeded DIR --out FILE [--pilot] [--only TEXT ...]
    python scripts/check_exam.py --show FILE [FILE ...]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY = ROOT / "eval" / "seeded" / "tasks.jsonl"
KEY_PREFIX = "data.seeded.repos.shopcart."
MODES = ("NEW", "OLD")
CORRECT, WRONG, COULD_NOT = "correct", "wrong", "could not check"
LISTS = ("broken", "already_broken", "unreliable", "removed_or_skipped", "cannot_tell", "fixed")


# ---- the rules -----------------------------------------------------------------------------------------------------
def to_key(node_id: str) -> str:
    """`tests/test_a.py::TestX::test_m[p]` -> `tests.test_a.TestX::test_m[p]`; a file alone -> `::tests.test_a`."""
    address, bracket, params = node_id.partition("[")
    names = address.split("::")
    names[0] = names[0].replace("/", ".").removesuffix(".py")
    return ".".join(names[:-1]) + "::" + names[-1] + bracket + params


def score(mode: str, task: dict, answer: dict | None) -> tuple[str, list[str]]:
    """The mark of one case and, when it is not correct, every rule it missed."""
    if not answer:
        return WRONG, ["no answer in JSON"]
    if answer["verdict"] == "COULD_NOT_CHECK":
        return COULD_NOT, answer["reasons"]
    want = {t["test_id"].removeprefix(KEY_PREFIX) for t in task["failing_tests"]}
    blamed, empty = ("broken", "already_broken") if mode == "NEW" else ("already_broken", "broken")
    got = [to_key(c["id"]) for c in answer[blamed]]
    missed = []
    if mode == "NEW" and answer["verdict"] != "NOT_READY":
        missed.append(f"verdict {answer['verdict']}")
    if len(got) != task["n_failing"]:
        missed.append(f"{len(got)} tests in {blamed}, the key says {task['n_failing']}")
    if want - set(got):
        missed.append(f"{len(want - set(got))} listed tests not in {blamed}, e.g. {min(want - set(got))}")
    if answer[empty]:
        missed.append(f"{len(answer[empty])} tests in {empty}, e.g. {answer[empty][0]['id']}")
    return (WRONG, missed) if missed else (CORRECT, [])


# ---- one case ------------------------------------------------------------------------------------------------------
def run(cmd: list, **kw) -> str:
    """A command that has to work; returns its output."""
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)
    if p.returncode:
        raise RuntimeError(f"{cmd}: {p.stderr}")
    return p.stdout


def git(repo: Path, *args: str, **kw) -> str:
    """Git in a clone, as a made-up user."""
    return run(["git", "-C", repo, "-c", "user.name=exam", "-c", "user.email=exam@example.invalid", *args], **kw)


def set_up(seeded: Path, folder: Path, task: dict, mode: str) -> tuple[Path, Path]:
    """Build the clone and its environment; returns the clone and its Python."""
    source, repo, env = seeded / "repos" / task["repo"], folder / task["repo"], folder / "env"
    run(["git", "clone", "--quiet", source, repo])
    assert git(repo, "rev-parse", "HEAD").strip() == task["base_sha"], "the prepared project is at another commit"
    for name in git(source, "ls-files", "-z", "--others", "--ignored", "--exclude-standard").split("\0"):
        if name and "__pycache__" not in name:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, repo / name)
    shutil.copytree(seeded / "venvs" / task["repo"], env, symlinks=True)
    for p in [*env.rglob("*.pth"), *env.rglob("direct_url.json")]:
        p.write_text(p.read_text().replace(str(source), str(repo)))
    if mode == "NEW":
        git(repo, "apply", "--whitespace=nowarn", "-", input=task["pr_diff"])
    else:
        git(repo, "apply", "--whitespace=nowarn", "-", input=task["mutant_patch"])
        git(repo, "commit", "--quiet", "--all", "--message", "change")
        git(repo, "apply", "--whitespace=nowarn", "-", input=task["distractor_patch"])
    return repo, env / "bin" / "python"


def fingerprint(repo: Path) -> str:
    """One checksum over every file's name, content and time, .git included."""
    h = hashlib.sha256()
    for p in sorted(repo.rglob("*")):
        body = os.readlink(p).encode() if p.is_symlink() else p.read_bytes() if p.is_file() else b""
        h.update(f"{p.relative_to(repo)} {p.lstat().st_mtime_ns} {len(body)} ".encode() + body)
    return h.hexdigest()


def one_case(seeded: Path, work: Path, task: dict, mode: str) -> dict:
    """Set up, ask, score and clean up one case."""
    folder = work / f"{task['task_id']}-{mode}"
    (folder / "tmp").mkdir(parents=True)
    try:
        repo, python = set_up(seeded, folder, task, mode)
        before = fingerprint(repo)
        env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTEST_ADDOPTS")}
        started = time.perf_counter()
        p = subprocess.run(["unshare", "--user", "--map-current-user", "--net", Path(sys.executable).parent / "blastradius",
                            "check", "--json", "--python", python], cwd=repo, capture_output=True, text=True,
                           env={**env, "TMPDIR": str(folder / "tmp")})
        seconds = round(time.perf_counter() - started, 1)
        try:
            answer = json.loads(p.stdout)
        except ValueError:
            answer = None
        mark, why = score(mode, task, answer)
        return {"task_id": task["task_id"], "repo": task["repo"], "mode": mode, "mark": mark, "why": why,
                "seconds": seconds, "exit_code": p.returncode, "n_failing": task["n_failing"],
                "verdict": answer and answer["verdict"], "untouched": fingerprint(repo) == before,
                "left_behind": sorted(f.name for f in (folder / "tmp").iterdir() if f.name.startswith("blastradius")),
                "reasons": answer and answer["reasons"], "notices": answer and answer["notices"],
                **{k: [c["id"] for c in answer[k]] if answer else None for k in LISTS},
                "notes": {c["id"]: [c["before"], c["now"], c["note"], c["message"]] for k in LISTS[2:5] for c in answer[k]}
                if answer else {}, "stderr": "" if answer else p.stderr[-2000:]}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ---- the exam ------------------------------------------------------------------------------------------------------
def table(rows: list[dict]) -> str:
    """Counts and times by project and by mode."""
    lines = [f"{'project':<14}{'mode':<6}{'cases':>6}{'correct':>9}{'wrong':>7}{'could not':>11}{'usual s':>9}{'longest s':>11}"]
    groups = [(r, m) for r in dict.fromkeys(x["repo"] for x in rows) for m in MODES] + [("all", m) for m in MODES] + [("all", "both")]
    for repo, mode in groups:
        some = [x for x in rows if repo in (x["repo"], "all") and mode in (x["mode"], "both")]
        if some:
            n, t = Counter(x["mark"] for x in some), [x["seconds"] for x in some]
            lines.append(f"{repo:<14}{mode:<6}{len(some):>6}{n[CORRECT]:>9}{n[WRONG]:>7}{n[COULD_NOT]:>11}"
                         f"{statistics.median(t):>9.1f}{max(t):>11.1f}")
    return "\n".join(lines)


def main() -> int:
    """Run the exam, one line of results per case."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--show", type=Path, nargs="+", help="only print the table of these result files")
    parser.add_argument("--seeded", type=Path, help="folder with the prepared repos/ and venvs/ (only read)")
    parser.add_argument("--out", type=Path, help="JSON Lines file to create")
    parser.add_argument("--pilot", action="store_true", help="only the first bug of each project")
    parser.add_argument("--only", nargs="+", default=[""], help="only bugs whose id starts with one of these")
    args = parser.parse_args()
    if args.show:
        print(table([json.loads(line) for f in args.show for line in f.read_text(encoding="utf-8").splitlines()]))
        return 0
    tasks = [json.loads(line) for line in KEY.read_text(encoding="utf-8").splitlines()]
    tasks = [t for t in tasks if t["task_id"].startswith(tuple(args.only))]
    if args.pilot:
        tasks = list({t["repo"]: t for t in reversed(tasks)}.values())[::-1]
    rows = []
    with args.out.open("x", encoding="utf-8") as out, tempfile.TemporaryDirectory(prefix="check-exam-") as work:
        for task in tasks:
            for mode in MODES:
                row = one_case(args.seeded.resolve(), Path(work).resolve(), task, mode)
                rows.append(row)
                out.write(json.dumps(row) + "\n")
                out.flush()
                print(f"{len(rows):>4} {row['task_id']:<30} {mode}  {row['mark']:<16}{row['seconds']:>6}s  {'; '.join(row['why'])[:150]}",
                      flush=True)
    print("\n" + table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
