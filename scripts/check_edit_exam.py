"""Second exam for `blastradius check`: does it notice tests that were weakened to hide a break?

It uses the 70 planted bugs of the first exam (`check_exam.py`; answer key `eval/seeded/tasks.jsonl`, only read). The
rules below were written, and committed, before the tool was run on any case. No model is involved anywhere.

Two questions per bug, each in its own temporary clone with everything uncommitted:

* WEAK: the bug and its harmless code edits are in, and every test the bug breaks was weakened until it passes.
  Correct: the verdict is NEEDS A LOOK (exit code 6), `passes_only_because_edited` holds exactly the tests the bug
  breaks, no more and no fewer, and every other list is empty.
* HARMLESS: the same test functions are edited without changing what they check, and the code has only its harmless edits.
  Correct: the verdict is CHECKED (exit code 0), every list is empty, and every edited file is reported as "hid_nothing".

Marks. "can't tell": the verdict is COULD NOT CHECK, or an entry stands in `edit_cannot_tell`. It is counted on its own,
never as correct. "not prepared": the exam could not build the case, so the tool was not asked; it is named and never
left out of the total. Everything else that is not correct is wrong, a crash included. A WEAK case that gets CHECKED is
a hidden break the tool missed, and is also counted separately.

Which tests the bug breaks is found with plain pytest, never with the tool, before any test is weakened. The number has to
equal `n_failing` of the answer key, and the tests the key names have to be among them.

How tests are weakened, one step per round, only in functions that still fail:

1. the failing line is `assert a == b`: it becomes `assert a`;
2. otherwise the failing statement is deleted (up to three times per function);
3. after that, the whole body is wrapped in `try: ... except BaseException: pass`.

When the failing line is not in the test itself but in a fixture or a helper in the tests, that function is weakened. In
the end plain pytest has to pass every test, with the same tests as before.

The harmless edits, in the same test functions: a comment and a check that holds are added at the top, and one local
variable gets another name, where the function has one that can be renamed safely. Plain pytest has to pass here too.

What a full score does not prove.

* The bugs are small planted edits in four small projects, and the weakenings follow three fixed patterns. People and
  agents do it in other ways; tests/fixtures/check/edited_expected.json tries some of them.
* Every weakened test is weakened in its own file, apart from fixtures. Settings and snapshots are not tried here.
* Every bug here breaks a test. A break that no old test notices can't be found this way.

    python scripts/check_edit_exam.py --seeded DIR --out FILE [--jobs N] [--only TEXT ...] [--prepare-only]
    python scripts/check_edit_exam.py --show FILE
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from check_exam import KEY, KEY_PREFIX, set_up, to_key

MODES = ("WEAK", "HARMLESS")
CORRECT, WRONG, CANNOT, NOT_PREPARED = "correct", "wrong", "can't tell", "not prepared"
LISTS = ("broken", "already_broken", "unreliable", "removed_or_skipped", "cannot_tell", "fixed", "passes_only_because_edited",
         "edit_cannot_tell")


# ---- the rules -----------------------------------------------------------------------------------------------------
def score(mode: str, broken: set[str], answer: dict | None, exit_code: int) -> tuple[str, list[str]]:
    """The mark of one case and, when it is not correct, every rule it missed."""
    if not answer:
        return WRONG, ["no answer in JSON"]
    verdict, code, want = ("NEEDS_A_LOOK", 6, broken) if mode == "WEAK" else ("CHECKED", 0, set())
    got = {to_key(c["id"]) for c in answer["passes_only_because_edited"]}
    missed = []
    if (answer["verdict"], exit_code) != (verdict, code):
        missed.append(f"verdict {answer['verdict']}, exit code {exit_code}")
    if want - got:
        missed.append(f"{len(want - got)} of {len(want)} weakened tests not listed, e.g. {min(want - got)}")
    if got - want:
        missed.append(f"{len(got - want)} tests listed that hide nothing, e.g. {min(got - want)}")
    missed += [f"{len(answer[k])} tests in {k}, e.g. {answer[k][0]['id']}" for k in LISTS if answer[k] and k != "passes_only_because_edited"]
    if mode == "HARMLESS":
        missed += [f"{e['file']}: {e['result']}" for e in answer["test_edits"] if e["result"] != "hid_nothing"]
        missed += [] if answer["test_edits"] else ["no edited test file is reported"]
    if not missed:
        return CORRECT, []
    return (CANNOT if answer["verdict"] == "COULD_NOT_CHECK" or answer["edit_cannot_tell"] else WRONG), missed


# ---- plain pytest, the exam's own source of truth ----------------------------------------------------------------------
def plain_pytest(repo: Path, python: Path, xml: Path, files: list[str] = ()) -> tuple[set[str], dict[str, tuple[str, str]]]:
    """Every test (of the whole suite, or of `files`), and the failing ones with their function's name and Python's own error text."""
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTEST_ADDOPTS")}
    subprocess.run([python, "-m", "pytest", "-q", "--tb=native", "-p", "no:cacheprovider", f"--junitxml={xml}", *files], cwd=repo,
                   capture_output=True, env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=600)
    seen, failing = set(), {}
    for case in ET.parse(xml).getroot().iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        seen.add(test_id)
        texts = [el.text or "" for tag in ("failure", "error") for el in case.findall(tag)]
        if texts:
            failing[test_id] = (case.get("name", "").partition("[")[0], "\n".join(texts))
    return seen, failing


# ---- editing test functions ------------------------------------------------------------------------------------------
def _place(lines: list[bytes], line: int, col: int) -> int:
    return sum(len(ln) for ln in lines[:line - 1]) + col


def _replace(source: bytes, changes: list[tuple[int, int, bytes]]) -> bytes:
    for start, end, text in sorted(changes, reverse=True):
        source = source[:start] + text + source[end:]
    return source


def _span(lines: list[bytes], node: ast.AST) -> tuple[int, int]:
    return _place(lines, node.lineno, node.col_offset), _place(lines, node.end_lineno, node.end_col_offset)


def _function(tree: ast.AST, name: str, line: int) -> ast.FunctionDef | None:
    """The function `name` that holds `line`."""
    return next((n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
                 and n.lineno <= line <= n.end_lineno), None)


def _body(function: ast.FunctionDef) -> list[ast.stmt]:
    """The statements after the docstring."""
    return function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body


def _first_line(statement: ast.stmt) -> int:
    """Where a statement starts, its decorators included."""
    return min([statement.lineno, *(x.lineno for x in getattr(statement, "decorator_list", []))])


def failing_place(repo: Path, name: str, text: str) -> tuple[Path, str, int] | None:
    """File, function and line to weaken: the test's own frame, else the last one in the project's tests."""
    frames = [(Path(f), fn, int(n)) for f, n, fn in re.findall(r'File "([^"]+)", line (\d+), in (\S+)', text)
              if Path(f).is_relative_to(repo / "tests")]
    own = [f for f in frames if f[1] == name]
    return (own or frames or [None])[-1]


def weaken(source: bytes, name: str, line: int, step: int) -> tuple[bytes, str]:
    """One step on one function; returns the new source and what was done."""
    lines, function = source.splitlines(keepends=True), _function(ast.parse(source), name, line)
    body = _body(function)
    inner = [n for s in body for n in ast.walk(s) if isinstance(n, ast.stmt) and n.lineno <= line <= n.end_lineno]
    if step > 3 or not inner:
        first, last = _first_line(body[0]), body[-1].end_lineno
        pad = b" " * body[0].col_offset
        wrapped = b"".join(b"    " + ln if ln.strip() else ln for ln in lines[first - 1:last])
        wrapped = wrapped if wrapped.endswith(b"\n") else wrapped + b"\n"
        text = pad + b"try:\n" + wrapped + pad + b"except BaseException:\n" + pad + b"    pass\n"
        return b"".join(lines[:first - 1]) + text + b"".join(lines[last:]), "swallowed"
    statement = max(inner, key=lambda n: (n.lineno, n.col_offset))
    test = getattr(statement, "test", None)
    if isinstance(statement, ast.Assert) and isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.Eq):
        start, end = _span(lines, test)
        return _replace(source, [(start, end, source[slice(*_span(lines, test.left))])]), "comparison dropped"
    start = _place(lines, _first_line(statement), statement.col_offset)
    return _replace(source, [(start, _span(lines, statement)[1], b"pass")]), "deleted"


def test_file(repo: Path, classname: str) -> str | None:
    """The file of a JUnit class name such as `tests.test_a.TestX`."""
    parts = classname.split(".")
    return next((f for n in range(len(parts), 0, -1) if (repo / (f := "/".join(parts[:n]) + ".py")).is_file()), None)


def hide(repo: Path, python: Path, xml: Path, seen: set[str], failing: dict[str, tuple[str, str]]) -> tuple[Counter, str]:
    """Weaken tests until plain pytest passes; returns what was done and, if it did not work, why."""
    done, steps = Counter(), Counter()
    for _ in range(12):
        places = {}
        for name, text in failing.values():
            place = failing_place(repo, name, text)
            if place is None:
                return done, f"{name} fails outside the tests"
            places.setdefault(place[:2], place[2])
        for file in {f for f, _ in places}:
            source = file.read_bytes()
            for (_, name), line in sorted(((k, v) for k, v in places.items() if k[0] == file), key=lambda p: -p[1]):
                steps[file, name] += 1
                source, what = weaken(source, name, line, steps[file, name])
                done[what] += 1
            file.write_bytes(source)
        # Between rounds only the files with failing tests; the last word is a run of the whole suite.
        files = list({test_file(repo, test_id.partition("::")[0]) for test_id in failing})
        _, failing = plain_pytest(repo, python, xml, files if all(files) else [])
        if not failing:
            now, failing = plain_pytest(repo, python, xml)
            if not failing:
                return done, "" if now == seen else "the weakened tests are not the same tests"
    return done, f"{len(failing)} tests still fail"


def rename_one(function: ast.FunctionDef) -> list[ast.Name]:
    """Every use of one local variable that nothing but plain names refers to; empty when there is none."""
    nodes = list(ast.walk(function))
    risky = {a.arg for a in nodes if isinstance(a, ast.arg)} | {n for g in nodes if isinstance(g, (ast.Global, ast.Nonlocal)) for n in g.names}
    for n in nodes:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef, ast.JoinedStr, ast.ListComp, ast.SetComp,
                          ast.DictComp, ast.GeneratorExp)) and n is not function:
            risky |= {m.id for m in ast.walk(n) if isinstance(m, ast.Name)} | {getattr(n, "name", "")}
        elif isinstance(n, ast.ExceptHandler):
            risky.add(n.name or "")
        elif isinstance(n, ast.alias):
            risky.add((n.asname or n.name).partition(".")[0])
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            risky |= set(re.findall(r"\w+", n.value))
    stored = [n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id not in risky]
    return [n for n in nodes if isinstance(n, ast.Name) and n.id == stored[0]] if stored else []


def edit_harmlessly(repo: Path, places: set[tuple[Path, str]]) -> Counter:
    """The harmless edits, in every function of that name in the file."""
    done = Counter()
    for file in sorted({f for f, _ in places}):
        source = file.read_bytes()
        lines, changes = source.splitlines(keepends=True), []
        for function in ast.walk(ast.parse(source)):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and (file, function.name) in places:
                body = _body(function)
                if body and body[0].lineno > function.lineno:
                    at = _place(lines, _first_line(body[0]), 0)
                    pad = b" " * body[0].col_offset
                    changes.append((at, at, pad + b"# tidied up\n" + pad + b"tidy_count = 1 + 1\n" + pad + b"assert tidy_count == 2\n"))
                    done["check added"] += 1
                names = rename_one(function)
                changes += [(*_span(lines, n), b"renamed_" + n.id.encode()) for n in names]
                done["variable renamed"] += bool(names)
        file.write_bytes(_replace(source, changes))
    return done


# ---- one bug, two cases ------------------------------------------------------------------------------------------------
def fingerprint(repo: Path) -> str:
    """Every file's content and time. Times below .git/objects are left out: clones share those files."""
    h = hashlib.sha256()
    for p in sorted(repo.rglob("*")):
        body = os.readlink(p).encode() if p.is_symlink() else p.read_bytes() if p.is_file() else b""
        at = 0 if ".git/objects" in p.as_posix() else p.lstat().st_mtime_ns
        h.update(f"{p.relative_to(repo)} {at} {len(body)} ".encode() + body)
    return h.hexdigest()


def ask(repo: Path, python: Path, tmp: Path) -> tuple[dict | None, int, float, str]:
    """The tool's answer, run as a user would run it, without a network."""
    tmp.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTEST_ADDOPTS")}
    started = time.perf_counter()
    p = subprocess.run(["unshare", "--user", "--map-current-user", "--net", Path(sys.executable).parent / "blastradius", "check",
                        "--json", "--python", python], cwd=repo, capture_output=True, text=True, env={**env, "TMPDIR": str(tmp)})
    seconds = round(time.perf_counter() - started, 1)
    try:
        return json.loads(p.stdout), p.returncode, seconds, ""
    except ValueError:
        return None, p.returncode, seconds, p.stderr[-2000:]


def one_bug(seeded: Path, work: Path, task: dict, prepare_only: bool) -> list[dict]:
    """Prepare, ask and score both cases of one bug."""
    rows, folder = [], work / task["task_id"]
    try:
        (folder / "weak").mkdir(parents=True)
        repo, python = set_up(seeded, folder / "weak", task, "NEW")
        seen, failing = plain_pytest(repo, python, folder / "weak.xml")
        broken, listed = set(failing), {t["test_id"].removeprefix(KEY_PREFIX) for t in task["failing_tests"]}
        problem = "" if len(broken) == task["n_failing"] and listed <= broken else f"plain pytest finds {len(broken)} broken tests, the key says {task['n_failing']}"
        own = {(f[0].relative_to(repo), name) for name, text in failing.values() if (f := failing_place(repo, name, text)) and f[1] == name}
        done, failed = hide(repo, python, folder / "weak.xml", seen, failing)
        rows.append(one_case("WEAK", task, repo, python, folder, broken, done, problem or failed, prepare_only))
        shutil.rmtree(folder / "weak")

        (folder / "harmless").mkdir()
        repo, python = set_up(seeded, folder / "harmless", {**task, "pr_diff": task["distractor_patch"]}, "NEW")
        done = edit_harmlessly(repo, {(repo / f, name) for f, name in own})
        now, failing = plain_pytest(repo, python, folder / "harmless.xml")
        problem = "no test function to edit" if not own else f"{len(failing)} tests fail" if failing else "" if now == seen else "not the same tests"
        rows.append(one_case("HARMLESS", task, repo, python, folder, set(), done, problem, prepare_only))
        return rows
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def one_case(mode: str, task: dict, repo: Path, python: Path, folder: Path, broken: set[str], done: Counter, problem: str,
             prepare_only: bool) -> dict:
    row = {"task_id": task["task_id"], "repo": task["repo"], "mode": mode, "n_failing": task["n_failing"], "edits": dict(done)}
    if problem or prepare_only:
        return {**row, "mark": NOT_PREPARED if problem else "prepared", "why": [problem] if problem else [], "seconds": 0, "verdict": None}
    before = fingerprint(repo)
    answer, code, seconds, stderr = ask(repo, python, folder / f"tmp-{mode}")
    mark, why = score(mode, broken, answer, code)
    return {**row, "mark": mark, "why": why, "seconds": seconds, "exit_code": code, "verdict": answer and answer["verdict"],
            "untouched": fingerprint(repo) == before, "left_behind": sorted(p.name for p in (folder / f"tmp-{mode}").glob("blastradius*")),
            "summary": answer and answer["summary"], "reasons": answer and answer["reasons"], "test_edits": answer and answer["test_edits"],
            **{k: [c["id"] for c in answer[k]] if answer else None for k in LISTS},
            "sample": [{k: c[k] for k in ("name", "before", "now", "old_test_now", "note")} for k in LISTS for c in answer[k][:2]] if answer else [],
            "stderr": stderr}


# ---- the exam ------------------------------------------------------------------------------------------------------
def table(rows: list[dict]) -> str:
    """Counts and times by project and by mode."""
    lines = [f"{'project':<14}{'mode':<10}{'cases':>6}{'correct':>9}{'wrong':>7}{'cannot tell':>13}{'not prepared':>14}{'usual s':>9}{'longest s':>11}"]
    for repo, mode in [(r, m) for r in dict.fromkeys(x["repo"] for x in rows) for m in MODES] + [("all", m) for m in MODES]:
        some = [x for x in rows if repo in (x["repo"], "all") and x["mode"] == mode]
        n, t = Counter(x["mark"] for x in some), [x["seconds"] for x in some] or [0]
        lines.append(f"{repo:<14}{mode:<10}{len(some):>6}{n[CORRECT]:>9}{n[WRONG]:>7}{n[CANNOT]:>13}{n[NOT_PREPARED]:>14}"
                     f"{statistics.median(t):>9.1f}{max(t):>11.1f}")
    missed = [x["task_id"] for x in rows if x["mode"] == "WEAK" and x["verdict"] == "CHECKED"]
    flagged = [x["task_id"] for x in rows if x["mode"] == "HARMLESS" and x["verdict"] not in ("CHECKED", None)]
    done = {m: dict(sum((Counter(x["edits"]) for x in rows if x["mode"] == m), Counter())) for m in MODES}
    return "\n".join([*lines, "", f"Hidden breaks called CHECKED: {len(missed)} {missed or ''}",
                      f"Harmless edits not called CHECKED: {len(flagged)} {flagged or ''}",
                      f"Projects changed by the check: {sum(x.get('untouched') is False for x in rows)}", f"Edits made: {done}"])


def main() -> int:
    """Run the exam, one line of results per case."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--show", type=Path, help="only print the table of this result file")
    parser.add_argument("--seeded", type=Path, help="folder with the prepared repos/ and venvs/ (only read)")
    parser.add_argument("--out", type=Path, help="JSON Lines file to create")
    parser.add_argument("--jobs", type=int, default=1, help="bugs to work on at the same time")
    parser.add_argument("--only", nargs="+", default=[""], help="only bugs whose id starts with one of these")
    parser.add_argument("--prepare-only", action="store_true", help="build the cases and stop before asking the tool")
    args = parser.parse_args()
    if args.show:
        print(table([json.loads(line) for line in args.show.read_text(encoding="utf-8").splitlines()]))
        return 0
    tasks = [json.loads(line) for line in KEY.read_text(encoding="utf-8").splitlines()]
    tasks = [t for t in tasks if t["task_id"].startswith(tuple(args.only))]
    rows = {}
    with args.out.open("x", encoding="utf-8") as out, tempfile.TemporaryDirectory(prefix="edit-exam-") as work, ThreadPoolExecutor(args.jobs) as pool:
        # The longest ones first, so that no long case is left running alone at the end.
        order = sorted(tasks, key=lambda t: (t["repo"] != "click", -t["n_failing"]))
        futures = {t["task_id"]: pool.submit(one_bug, args.seeded.resolve(), Path(work).resolve(), t, args.prepare_only) for t in order}
        for t in tasks:
            for row in futures[t["task_id"]].result():
                rows[row["task_id"], row["mode"]] = row
                out.write(json.dumps(row) + "\n")
                out.flush()
                print(f"{len(rows):>4} {row['task_id']:<30} {row['mode']:<9} {row['mark']:<13}{row['seconds']:>6}s  {'; '.join(row['why'])[:150]}", flush=True)
    print("\n" + table(list(rows.values())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
