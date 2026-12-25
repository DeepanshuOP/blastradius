"""`blastradius check` (D-72): the rules, the example project, and how the command treats the user's machine."""

from __future__ import annotations

import ast
import itertools
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from src.check import decide as d
from src.check import project as pj
from src.check.runner import Outcome
from tests.check_projects import (EXAMPLE, FIXTURES, ROOT, commit, example, git, new_project, run_check, snapshot,
                                  user_python, write)

TABLE = json.loads((FIXTURES / "decide_table.json").read_text())
EXPECTED = json.loads((EXAMPLE / "EXPECTED.json").read_text())
SLOW = {"calc.py": "X = 1\n", "tests/test_x.py": "import time\n\n\ndef test_slow():\n    time.sleep(120)\n"}


@pytest.fixture(scope="module")
def python(tmp_path_factory) -> Path:
    return user_python(tmp_path_factory.mktemp("py") / "env")


# ---- the rules ------------------------------------------------------------------------------------------------------
def _read_side(states: tuple[str, ...]) -> str:
    """The fixture's `how_a_side_is_read`, written a second time on purpose, straight from its words."""
    if all(s in ("pass", "xpass") for s in states):
        return "pass"
    for word in ("fail", "skip", "xfail", "gone"):
        if all(s == word for s in states):
            return word
    passes, fails, reruns = (sum(s in group for s in states) for group in (("pass", "xpass"), ("fail",), ("rerun",)))
    if passes + fails + reruns == len(states) and (reruns or passes and fails):
        return "mixed"
    return "unclear"


def test_every_combination_of_three_runs_follows_the_hand_written_table() -> None:
    """All 9 x 9 x 9 states on each side, 531,441 pairs: each gets the table's answer and none is dropped."""
    triples = list(itertools.product(d.STATES, repeat=3))
    reads = {t: _read_side(t) for t in triples}
    assert {t: d.side(t) for t in triples} == reads
    assert set(reads.values()) == set(TABLE["columns_now"])
    one_of_each: dict[str, list] = {}
    for t, word in reads.items():
        one_of_each.setdefault(word, []).append(t)
    checked = 0
    for (b, befores), (n, nows) in itertools.product(one_of_each.items(), repeat=2):
        cell = TABLE["rows_before"][b][TABLE["columns_now"].index(n)]
        want = {"removed": "removed_or_skipped"}.get(cell.rstrip("!"), cell.rstrip("!"))
        blocks = cell.endswith("!") or want == "cannot_tell"
        for before, now in itertools.product(befores, nows):
            assert d.classify(before, now) == (want, blocks), (before, now)
            checked += 1
    assert checked == 9 ** 6


def test_every_cell_gets_words_and_the_right_verdict() -> None:
    sample = {_read_side(t): t for t in itertools.product(d.STATES, repeat=3)}
    for b, n in itertools.product(TABLE["rows_before"], TABLE["columns_now"]):
        case = d.Case("tests/test_x.py::test_x", sample[b], sample[n])
        out = d.decide([case], "abc1234")
        cell = TABLE["rows_before"][b][TABLE["columns_now"].index(n)]
        want = ("NOT_READY" if cell in ("broken", "removed") else
                "COULD_NOT_CHECK" if cell.endswith("!") or cell == "cannot_tell" else "CHECKED")
        assert out.verdict == want, (b, n, cell)
        assert sum(len(v) for v in out.lists.values()) == (cell != "-")
        assert cell == "-" or case.note


def test_edited_tests_follow_the_hand_written_table() -> None:
    """Every combination of how a test read before, now, and in its old version on the new code."""
    table = json.loads((FIXTURES / "edited_table.json").read_text())
    columns, sample = table["columns_old_version_on_new_code"], {_read_side(t): t for t in itertools.product(d.STATES, repeat=3)}
    words = {"-": d.OK, "edited": d.EDITED, "cannot_tell": d.EDIT_UNCLEAR}
    for b, n, o in itertools.product(table["rows_before"], TABLE["columns_now"], columns):
        want = words[table["rows_before"][b][columns.index(o)]] if n == "pass" else d.OK
        assert d.classify_edit(sample[b], sample[n], sample[o]) == want, (b, n, o)
        case = d.Case("tests/test_x.py::test_x", sample[b], sample[n], old_test=sample[o], old_message="assert 11 == 6")
        out = d.decide([case], "abc1234")
        if want == d.OK:
            assert not out.lists[d.EDITED] + out.lists[d.EDIT_UNCLEAR]
        else:
            assert (out.verdict, out.lists[want], bool(case.note)) == (d.NEEDS_A_LOOK, [case], True)
    three = ("pass",) * 3
    assert d.classify_edit(three, three, ()) == d.OK, "nothing was tried"
    assert d.classify_edit(("pass",), ("pass",), ("fail",)) == d.classify_edit(three, three, ("fail",) * 2) == d.EDIT_UNCLEAR


def test_which_verdict_wins() -> None:
    order = json.loads((FIXTURES / "edited_table.json").read_text())["verdicts_first_wins"]
    p, f, u = ("pass",) * 3, ("fail",) * 3, ("pass", "fail", "unfinished")
    makes = {"NOT_READY": [d.Case("a", p, f)], "NEEDS_A_LOOK": [d.Case("b", p, p, old_test=f)], "COULD_NOT_CHECK": [d.Case("c", p, u)],
             "NO_TESTS": [], "CHECKED": [d.Case("e", p, p)]}
    for k, first in enumerate(order[:3]):
        for other in order[k:]:
            fresh = [d.Case(c.id, c.before, c.now, old_test=c.old_test) for c in makes[first] + makes[other]]
            assert d.decide(fresh, "abc").verdict == first
    assert d.decide([d.Case("b", p, p, old_test=f)], "abc", untrusted=["x"]).verdict == "COULD_NOT_CHECK"


def test_nobody_is_blamed_on_fewer_than_three_runs() -> None:
    for before, now in [(("pass",), ("fail",)), (("fail",) * 2, ("fail",) * 3), (("pass",) * 3, ("gone",))]:
        assert d.classify(before, now) == ("cannot_tell", True)


def test_blocked_write_is_never_already_broken() -> None:
    for before, now in itertools.product(itertools.product(("fail", "blocked"), repeat=3), repeat=2):
        want = "cannot_tell" if "blocked" in before + now else "already_broken"
        assert d.classify(before, now)[0] == want


def test_confirmed_break_counts_even_when_time_ran_out_but_not_when_untrusted() -> None:
    def broken():
        return [d.Case("t.py::test_a", ("pass",) * 3, ("fail",) * 3)]
    assert d.decide(broken(), "abc", unfinished=["Time ran out."]).verdict == d.NOT_READY
    out = d.decide(broken(), "abc", untrusted=["The old code loaded the new code."])
    assert out.verdict == d.COULD_NOT_CHECK and not any(out.lists.values())


def test_a_rerun_counts_as_a_failure_in_the_note() -> None:
    out = d.decide([d.Case("t.py::test_a", ("pass",) * 3, ("rerun",) * 3)], "abc")
    assert out.verdict == d.COULD_NOT_CHECK
    assert "failed 0 of 3 times before, 3 of 3 now" in out.lists[d.UNRELIABLE][0].note


def test_exit_codes_are_distinct_and_leave_pythons_own_alone() -> None:
    assert d.EXIT_CODES == {"CHECKED": 0, "NOT_READY": 3, "NO_TESTS": 4, "COULD_NOT_CHECK": 5, "NEEDS_A_LOOK": 6}


# ---- the example project ----------------------------------------------------------------------------------------------
def test_example_project_gives_the_hand_written_answer(tmp_path, python) -> None:
    repo = example(tmp_path / "shop")
    state = [git(repo, *a.split()) for a in ("status --porcelain", "rev-parse HEAD", "branch -a", "worktree list")]
    before = snapshot(repo)              # after `git status`, which refreshes the index by itself
    code, answer, err = run_check(repo, python=python, tmp=tmp_path / "tmp")
    assert snapshot(repo) == before, "the checked project's files or .git changed"
    assert [git(repo, *a.split()) for a in ("status --porcelain", "rev-parse HEAD", "branch -a", "worktree list")] == state
    assert (answer["verdict"], answer["exit_code"], code) == (EXPECTED["verdict"], EXPECTED["exit_code"], EXPECTED["exit_code"])
    assert answer["changed_files"] == EXPECTED["changed_files"]
    for key in d.LISTS:
        assert [c["name"] for c in answer[key]] == EXPECTED[key], key
        assert all(len(c["before"]) == len(c["now"]) == 3 for c in answer[key])
    assert answer["edited_tests"] == EXPECTED["edited_tests"]
    assert all(any(want in n for n in answer["notices"]) for want in EXPECTED["notice_must_contain"])
    assert not any(name in json.dumps([answer[k] for k in d.LISTS]) for name in EXPECTED["never_listed"])
    assert set(answer) == {"schema", "verdict", "exit_code", "summary", "compared_with", "project", "python", "changed_files",
                           *d.LISTS, "edited_tests", "test_edits", "moved_tests", "notices", "reasons"}
    assert "Running all tests (new code)" in err and "Repeating failing tests, 2 of 3 (old code)" in err


def test_every_word_of_the_schema_is_listed_and_no_other_can_appear() -> None:
    """Agents read these words, so a new or a lost one is a change of the schema.

    The plugin writes words too, so its code is searched as well, and a word nobody listed never gets out.
    """
    from src.check import report
    words = {"pass", "fail", "skip", "xfail", "xpass", "gone", "rerun", "blocked", "unfinished"}
    assert set(report.OUTCOMES) == words and all(report.OUTCOMES.values())
    assert set(d.STATES) == words
    plugin = ast.parse((ROOT / "src/check/plugin/br_check_plugin.py").read_text())
    said = {word for f in plugin.body if isinstance(f, ast.FunctionDef) and f.name in ("_state", "_fail_state")
            for r in ast.walk(f) if isinstance(r, ast.Return) for word in _results(r.value)}
    assert said == {"pass", "fail", "skip", "xfail", "xpass", "rerun", "blocked"}
    case = d.Case("tests/test_x.py::test_x", ("pass",) * 3, ("flaky",) * 3)
    outcome = Outcome(d.Decision("CHECKED", {**{k: [] for k in d.LISTS}, d.CANNOT_TELL: [case]}, []))
    with pytest.raises(ValueError, match="flaky"):
        report.as_json(outcome)


def _results(value: ast.expr) -> list:
    """The values a returned expression can have: both arms of ``a if test else b``."""
    if isinstance(value, ast.IfExp):
        return _results(value.body) + _results(value.orelse)
    assert isinstance(value, ast.Constant), ast.dump(value)
    return [value.value]


def test_example_project_text_is_the_hand_written_text(tmp_path, python) -> None:
    repo = example(tmp_path / "shop")
    (tmp_path / "tmp").mkdir()
    p = subprocess.run([Path(sys.executable).parent / "blastradius", "check", "--python", python], cwd=repo, text=True,
                       capture_output=True, env={**os.environ, "TMPDIR": str(tmp_path / "tmp")}, timeout=120)
    short = git(repo, "rev-parse", "HEAD")[:7]
    assert p.stdout.replace(short, "<id>") == (EXAMPLE / "EXPECTED.txt").read_text()


# ---- repeats, links and git's helpers ---------------------------------------------------------------------------------------
def test_a_failure_on_the_old_side_alone_starts_the_repeats(tmp_path, python) -> None:
    test = "from calc import X\n\n\ndef test_x():\n    assert X == 1\n"
    repo = new_project(tmp_path / "proj", {"calc.py": "X = 2\n", "tests/test_x.py": test})
    write(repo, {"calc.py": "X = 1\n"})
    _, answer, _ = run_check(repo, python=python, tmp=tmp_path / "tmp")
    assert [(c["name"], c["before"], c["now"]) for c in answer["fixed"]] == [("test_x", ["fail"] * 3, ["pass"] * 3)]


def test_write_through_a_link_to_the_real_project_is_stopped(tmp_path, python) -> None:
    link = tmp_path / "elsewhere"
    test = f"def test_w():\n    open({str(link / 'out.txt')!r}, 'w').close()\n"
    repo = new_project(tmp_path / "proj", {"tests/test_w.py": test, "tests/test_y.py": "def test_y():\n    pass\n"})
    link.symlink_to(repo)
    write(repo, {"a.py": ""})
    before = snapshot(repo)
    code, answer, _ = run_check(repo, python=python, tmp=tmp_path / "tmp")
    assert (code, [c["name"] for c in answer["cannot_tell"]]) == (5, ["test_w"])
    assert snapshot(repo) == before


def test_git_starts_no_file_system_monitor_and_no_hook(tmp_path) -> None:
    repo = new_project(tmp_path / "proj", {"a.py": "1"})
    helper = tmp_path / "helper"
    helper.write_text(f"#!/bin/sh\ntouch {tmp_path / 'ran'}\n")
    helper.chmod(0o755)
    (repo / ".git" / "hooks").mkdir(exist_ok=True)
    (repo / ".git" / "hooks" / "post-checkout").symlink_to(helper)
    git(repo, "config", "core.fsmonitor", str(helper))
    write(repo, {"a.py": "2"})
    git(repo, "status")
    assert (tmp_path / "ran").exists(), "the helper would run if git were asked the usual way"
    (tmp_path / "ran").unlink()
    (tmp_path / "area").mkdir()
    pj.make_copies(pj.compare(repo), tmp_path / "area")
    assert not (tmp_path / "ran").exists()


# ---- time running out ------------------------------------------------------------------------------------------------------
def test_breaks_confirmed_before_a_whole_suite_rerun_survive_running_out_of_time() -> None:
    """A real break is clear after the short repeats; a flaky test then forces whole-suite reruns, which time cuts off."""
    from src.check.runner import Check, Run, Settings

    a, flaky, fine = "t.py::test_break", "t.py::test_flaky", "t.py::test_fine"

    def run(break_state, flaky_state):
        states = {a: break_state, flaky: flaky_state, fine: "pass"}
        return Run(0, items=set(states), results={i: {"state": s, "parent": None} for i, s in states.items()}, ended=True)

    class Prepared:
        def __init__(self, runs):
            self.runs = runs

        def run(self, files, timeout, extra=()):
            return self.runs.pop(0)

    old = Prepared([run("pass", "pass") for _ in range(3)])
    new = Prepared([run("fail", "fail"), run("fail", "pass"), run("fail", "fail")])
    cmp = pj.Comparison(Path("/nowhere"), "abc1234", "x", {"a.py": "M"})
    check = Check(cmp, old, new, Settings(), pj.Copies(Path("/a"), Path("/b")))
    real_repeat, calls = check._repeat, []

    def repeat(files, what):
        calls.append(files)
        check.deadline = 0 if files is None else float("inf")      # the whole-suite repeats get no time at all
        real_repeat(files, what)
    check._repeat = repeat
    check.run_all()
    assert calls == [["t.py"], None] and check.out_of_time
    check.judge()
    out = d.decide(check.cases(), "abc1234", untrusted=check.untrusted, unfinished=check.unfinished)
    assert out.verdict == d.NOT_READY and [c.id for c in out.lists[d.BROKEN]] == [a]


# ---- doubts that keep a failure on both sides from being blamed on the old code -------------------------------------------
def test_failure_that_looks_for_a_folder_that_is_not_copied(tmp_path, python) -> None:
    test = "def test_needs_node():\n    open('node_modules/left-pad/index.js')\n"
    repo = new_project(tmp_path / "proj", {".gitignore": "node_modules/\n", "tests/test_x.py": test, "tests/test_y.py": "def test_y():\n    pass\n"})
    write(repo, {"a.py": "X = 1\n", "node_modules/left-pad/index.js": "1"})
    code, answer, _ = run_check(repo, python=python, tmp=tmp_path / "tmp")
    assert (code, [c["name"] for c in answer["cannot_tell"]]) == (5, ["test_needs_node"])
    assert "node_modules" in answer["cannot_tell"][0]["note"]


def test_ignored_files_too_big_to_copy(tmp_path, monkeypatch) -> None:
    repo = new_project(tmp_path / "proj", {".gitignore": "*.bin\n"})
    write(repo, {"a.py": "", "a.bin": "12345", "b.bin": "12345"})
    monkeypatch.setattr(pj, "MAX_IGNORED_BYTES", 6)
    (tmp_path / "area").mkdir()
    copies = pj.make_copies(pj.compare(repo), tmp_path / "area")
    assert copies.left_out == ["b.bin"] and (copies.old / "a.bin").exists() and not (copies.old / "b.bin").exists()


@pytest.mark.parametrize("both, verdict", [(False, "COULD_NOT_CHECK"), (True, "CHECKED")])
def test_pytest_problem_that_is_not_a_failing_test(tmp_path, python, both, verdict) -> None:
    """Every test passes but pytest itself ends with an error code."""
    odd = "def pytest_sessionfinish(session):\n    session.exitstatus = 1\n"
    repo = new_project(tmp_path / "proj", {"conftest.py": odd if both else "", "tests/test_y.py": "def test_y():\n    pass\n"})
    write(repo, {"conftest.py": odd + "\n"})
    _, answer, _ = run_check(repo, python=python, tmp=tmp_path / "tmp")
    assert answer["verdict"] == verdict, answer


# ---- child processes -----------------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def ask_guard(tmp_path_factory):
    """Ask the guard, in a Python of its own, which of several commands it would refuse."""
    folder = tmp_path_factory.mktemp("guard")
    cfg = {"root": "/copy", "real": ["/real"], "prefix": sys.prefix, "other_sources": [], "names": [], "changed": [],
           "events": str(folder / "events"), "installed": True, "homes": ["/real"]}
    (folder / "config").write_text(json.dumps(cfg))
    env = {"BR_CHECK": str(folder / "config"), "PYTHONPATH": str(ROOT / "src/check/plugin"), "PATH": os.environ["PATH"]}

    def ask(expression: str) -> str:
        p = subprocess.run([sys.executable, "-B", "-c", f"import os, sys, br_check_guard as g; print({expression})"],
                           env=env, capture_output=True, text=True)
        assert p.returncode == 0, p.stderr
        return p.stdout.strip()
    return ask


def test_which_commands_would_start_a_python_nobody_watches(ask_guard) -> None:
    refuse = ["python -I x.py", "python3.11 -BE -c 1", "PYTHONPATH= python x.py", "PYTHONPATH=a python x.py", "env -i python x.py",
              "env -u PYTHONPATH python x.py", "cd /tmp && python -Bs -S x.py", "unset PYTHONPATH; python x.py",
              "export PYTHONPATH=a; python x.py", "sh -c 'python -I x.py'", "echo a | timeout 5 python -I -", "(python -I x.py)",
              "if true; then python -I x.py; fi", "PYTHONPATH= pytest", "true\npython -I x.py", "python \\\n -I x.py",
              "2>/dev/null python -I x.py", "python 2>&1 -I x.py", "env -i \\\n python x.py", "eval 'python -I x.py'", "echo $(python -I x.py)",
              "echo `python -I x.py`", "true && { python -I x.py; }", "python --check-hash-based-pycs always -I x.py"]
    allow = ["python x.py -I", "python -m x -S", "python -c 'import x' -E", "python -W error::ImportWarning x.py", "grep -E python -S",
             "python -Werror::SyntaxWarning x.py", "PYTHONPATH=a:$PYTHONPATH python x.py", "PYTHONPATH=a:${PYTHONPATH} python x.py",
             "echo python -I", "git commit -m 'python -I'", "env A=1 python x.py", "A=1 python x.py", "ls -S | sort", "pytest -E", "",
             "export PYTHONPATH=$(pwd)/src:$PYTHONPATH; python x.py", "python x.py  # don't -I", "echo a#b; python x.py", "timeout 5 grep python -E f",
             "python x.py > out.txt 2>&1", "echo '# python -I'"]
    got = ask_guard(f"[g._shell_shut_out(c, False) for c in {refuse + allow!r}]")
    answers = dict(zip(refuse + allow, ast.literal_eval(got)))
    assert [c for c in refuse if not answers[c]] == [] and [c for c in allow if answers[c]] == []


def test_a_child_python_has_the_same_modules_loaded_as_without_the_guard(ask_guard, tmp_path) -> None:
    plain = subprocess.run([sys.executable, "-B", "-c", "import sys; print(sorted(sys.modules))"], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"]}).stdout
    # Some Pythons load a sitecustomize of their own (Ubuntu's does), so that one may be there without the guard too.
    guarded = set(ast.literal_eval(ask_guard("sorted(sys.modules)")))
    assert "sitecustomize" in guarded
    assert guarded - set(ast.literal_eval(plain)) - {"sitecustomize"} == {"br_check_guard"}


# ---- the user's machine --------------------------------------------------------------------------------------------------
def test_runs_on_the_standard_library_alone(tmp_path, python) -> None:
    """Every import that is not standard library or this command's own is refused; the check still answers."""
    repo = new_project(tmp_path / "proj", {"tests/test_x.py": "def test_x():\n    pass\n"})
    write(repo, {"a.py": "X = 1\n"})
    guard = ("class G:\n    def find_spec(self, name, path=None, target=None):\n"
             "        top = name.partition('.')[0]\n"
             "        if top not in sys.stdlib_module_names and top != 'src': raise ImportError('refused: ' + name)\n"
             "sys.meta_path.insert(0, G())\n")
    code = f"import sys\n{guard}sys.path.insert(0, {str(ROOT)!r})\nfrom src.check.cli import main\nsys.exit(main())"
    p = subprocess.run([sys.executable, "-P", "-c", code, "check", "--python", str(python)], cwd=repo, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    short = git(repo, "rev-parse", "HEAD")[:7]
    assert p.stdout.endswith(f"Verdict: CHECKED. Nothing that worked at commit {short} is broken.\n")


def test_no_module_of_the_command_mentions_a_model_or_the_network() -> None:
    allowed = {"src", "br_check_guard"} | set(sys.stdlib_module_names) | {"pytest"}
    for path in [*(ROOT / "src" / "check").rglob("*.py"), ROOT / "src/agents/testrun.py", ROOT / "src/agents/gitops.py"]:
        names = {n for node in ast.walk(ast.parse(path.read_text())) for n in
                 ([a.name for a in node.names] if isinstance(node, ast.Import) else
                  [node.module or ""] if isinstance(node, ast.ImportFrom) else [])}
        assert {n.partition(".")[0] for n in names} <= allowed, path
        assert not names & {"socket", "urllib.request", "http.client", "ssl"} or path.name == "project.py", path


def test_plugin_folder_holds_only_what_the_tests_process_needs() -> None:
    """This folder is the only thing of BlastRadius that goes on the user's import path."""
    assert {p.name for p in (ROOT / "src/check/plugin").iterdir() if p.name != "__pycache__"} == {
        "br_check_plugin.py", "br_check_guard.py", "sitecustomize.py"}


def _start(repo: Path, tmp: Path, python: Path) -> tuple[subprocess.Popen, Path]:
    """Start a check that hangs in a test and wait until its copies exist and pytest runs."""
    tmp.mkdir()
    proc = subprocess.Popen([Path(sys.executable).parent / "blastradius", "check", "--python", python], cwd=repo,
                            env={**os.environ, "TMPDIR": str(tmp)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for _ in range(300):
        started = list(tmp.glob("blastradius-check-*/new1/events"))
        if started and '"start"' in started[0].read_text():
            return proc, started[0].parents[1]
        select_wait(0.1)
    proc.kill()
    raise AssertionError("the check never started a test")


def select_wait(seconds: float) -> None:
    """Wait without `time.sleep`, which this suite's conftest replaces."""
    import select

    select.select([], [], [], seconds)


def _alive(marker: str) -> list[str]:
    out = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
    return [ln for ln in out.splitlines() if marker in ln and "pytest" in ln and "br_check_plugin" in ln]


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_copies_are_private_and_gone_after_a_signal(tmp_path, python, number) -> None:
    repo = new_project(tmp_path / "proj", SLOW)
    write(repo, {"calc.py": "X = 2\n", ".env": "TOKEN=not-a-real-one"})
    proc, area = _start(repo, tmp_path / "tmp", python)
    assert area.stat().st_mode & 0o077 == 0, "other users can read the copies"
    assert (area / "new" / ".env").read_text() == (area / "old" / ".env").read_text() == "TOKEN=not-a-real-one"
    proc.send_signal(number)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 128 + number and out == "" and "There is no answer" in err
    assert list((tmp_path / "tmp").iterdir()) == []
    assert not _alive(str(area)), "a test process was left running"


def test_next_run_removes_what_a_killed_run_left_but_not_a_live_one(tmp_path, python) -> None:
    repo = new_project(tmp_path / "proj", SLOW)
    write(repo, {"calc.py": "X = 2\n", ".env": "TOKEN=not-a-real-one"})
    dead, dead_area = _start(repo, tmp_path / "tmp", python)
    dead.kill()
    dead.communicate()
    assert (dead_area / "new" / ".env").exists()
    os.killpg(int(subprocess.run(["pgrep", "-f", str(dead_area)], capture_output=True, text=True).stdout.split()[0]), signal.SIGKILL)
    other = new_project(tmp_path / "other", SLOW)
    write(other, {"calc.py": "X = 2\n"})
    env = {**os.environ, "TMPDIR": str(tmp_path / "tmp")}
    live = subprocess.Popen([Path(sys.executable).parent / "blastradius", "check", "--python", python], cwd=other, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(300):
        areas = [a for a in (tmp_path / "tmp").glob("blastradius-check-*") if a != dead_area and list(a.glob("new1/events"))]
        if areas and not dead_area.exists():
            break
        select_wait(0.1)
    assert not dead_area.exists(), "the killed run's copies are still there"
    try:
        from src.check.runner import clean_leftovers

        assert clean_leftovers(tmp_path / "tmp") == 0 and areas[0].exists(), "a running check lost its copies"
    finally:
        live.terminate()
        live.wait(30)
    assert list((tmp_path / "tmp").iterdir()) == []


# ---- choosing Python ---------------------------------------------------------------------------------------------------------
def test_own_python_is_used_when_named(tmp_path) -> None:
    """Also with a project package called src, and with BlastRadius's own editable install on that Python's path."""
    test = "from src.calc import X\n\n\ndef test_x():\n    assert X == 1\n"
    repo = new_project(tmp_path / "proj", {"src/__init__.py": "", "src/calc.py": "X = 1\n", "tests/test_x.py": test,
                                           "tests/test_y.py": "def test_y():\n    pass\n"})
    write(repo, {"src/calc.py": "X = 2\n"})
    code, answer, _ = run_check(repo, python=sys.executable, tmp=tmp_path / "tmp")
    assert (code, [c["name"] for c in answer["broken"]]) == (3, ["test_x"])
    assert answer["python"] == os.path.abspath(sys.executable)


def test_project_environment_is_found_and_ours_is_allowed_only_there(tmp_path, monkeypatch) -> None:
    repo = new_project(tmp_path / "proj", {"a.py": ""})
    own = user_python(repo / ".venv")
    write(repo, {"a.py": "X = 1\n"})
    cmp = pj.compare(repo)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    assert pj.find_python(cmp, repo).path == str(own)
    monkeypatch.setattr(sys, "prefix", str(repo / ".venv"))            # BlastRadius running from the project's own environment
    assert pj.find_python(cmp, repo).path == str(own)


# ---- edited tests and packages ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name, old, new, tests, packages", [
    ("pyproject.toml", "[project]\nname='a'\nversion='1'\n", "[project]\nname='a'\nversion='2'\n", False, False),
    ("pyproject.toml", "[project]\ndependencies=[]\n", "[project]\ndependencies=['x']\n", False, True),
    ("pyproject.toml", "", "[tool.pytest.ini_options]\naddopts='-k fast'\n", True, False),
    ("pyproject.toml", "", "not toml [", True, True),
    ("setup.cfg", "[metadata]\nversion=1\n", "[metadata]\nversion=2\n", False, False),
    ("setup.cfg", "[options]\ninstall_requires=a\n", "[options]\ninstall_requires=b\n", False, True),
    ("setup.cfg", "[tool:pytest]\n", "[tool:pytest]\naddopts=-x\n", True, False),
    ("setup.py", "1", "2", False, True), ("requirements-dev.txt", "a", "b", False, True), ("Pipfile.lock", "a", "b", False, True),
    ("uv.lock", "a", "b", False, True), ("tox.ini", "[tox]\nx=1\n", "[tox]\nx=2\n", False, False),
    ("tox.ini", "", "[pytest]\naddopts=-x\n", True, False), ("pytest.ini", "[pytest]\n", "[pytest]\naddopts=-x\n", True, False),
    ("tests/helpers.py", "1", "2", True, False), ("pkg/tests/__snapshots__/a.ambr", "1", "2", True, False),
    ("pkg/test_a.py", "1", "2", True, False), ("pkg/a_test.py", "1", "2", True, False), ("conftest.py", "1", "2", True, False),
    ("pkg/latest.py", "1", "2", False, False), ("unit_tests/helpers.py", "1", "2", True, False),
    ("contest/a.py", "1", "2", False, False), ("requirements.lock", "a", "b", False, True), ("pixi.lock", "a", "b", False, True),
])
def test_which_edits_count_as_tests_or_packages(tmp_path, name, old, new, tests, packages) -> None:
    repo = new_project(tmp_path / "proj", {name: old})
    write(repo, {name: new})
    cmp = pj.compare(repo)
    assert (pj.edited_tests(cmp, set()) == [name], pj.dependencies_changed(cmp) == [name]) == (tests, packages)


def test_copies_leave_out_caches_and_carry_ignored_files(tmp_path) -> None:
    repo = new_project(tmp_path / "proj", {"a.py": "X = 1\n", "gone.py": "", "dir/b.txt": "b"})
    write(repo, {"a.py": "X = 2\n", "gone.py": None, "new.py": "", ".env": "A=1", "__pycache__/a.cpython-311.pyc": "x",
                 "pkg.egg-info/x": "1", "pkg.egg-info/__pycache__/y.pyc": "1"})
    user_python(repo / ".venv")
    area = tmp_path / "area"
    area.mkdir()
    copies = pj.make_copies(pj.compare(repo), area)

    def names(side):
        return {p.relative_to(side).as_posix() for p in side.rglob("*") if p.is_file() and ".git" not in p.relative_to(side).parts}
    assert names(copies.old) == {".gitignore", "a.py", "gone.py", "dir/b.txt", ".env", "pkg.egg-info/x"}
    assert names(copies.new) == {".gitignore", "a.py", "new.py", "dir/b.txt", ".env", "pkg.egg-info/x"}
    assert ((copies.old / "a.py").read_text(), (copies.new / "a.py").read_text()) == ("X = 1\n", "X = 2\n")
    assert git(copies.new, "status", "--porcelain").split() == git(repo, "status", "--porcelain").split()


def test_fingerprint_sees_added_edited_and_deleted_files_but_not_caches(tmp_path) -> None:
    repo = new_project(tmp_path / "proj", {"a.py": "1", "b.py": "1"})
    first = pj.fingerprint(repo)
    write(repo, {".git/x": "1", "__pycache__/a.pyc": "1", ".pytest_cache/x": "1", "node_modules/x": "1"})
    assert pj.fingerprint(repo) == first
    write(repo, {"a.py": "22", "b.py": None, "c.py": "1"})
    now = pj.fingerprint(repo)
    assert {p for p in first.keys() | now.keys() if first.get(p) != now.get(p)} == {"a.py", "b.py", "c.py"}


def test_stale_file_times_do_not_make_git_rewrite_its_index(tmp_path) -> None:
    """`git diff` refreshes `.git/index` when a file's time changed but its content did not (a copied project)."""
    repo = new_project(tmp_path / "proj", {"a.py": "1", "b.py": "1"})
    write(repo, {"a.py": "2"})
    os.utime(repo / "b.py", (1_700_000_000, 1_700_000_000))
    before = snapshot(repo)
    cmp = pj.compare(repo)
    (tmp_path / "area").mkdir()
    pj.make_copies(cmp, tmp_path / "area")
    assert snapshot(repo) == before
    assert cmp.changed == {"a.py": "M"}


def test_closest_fork_from_main_is_used(tmp_path) -> None:
    """Local main moved on after origin/main: the branch left the local one."""
    repo = new_project(tmp_path / "proj", {"a.py": "1"})
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    write(repo, {"a.py": "2"})
    left_here = commit(repo)
    git(repo, "checkout", "--quiet", "-b", "feature")
    write(repo, {"a.py": "3"})
    commit(repo)
    cmp = pj.compare(repo)
    assert (cmp.base, cmp.why) == (left_here, "where your branch left main")


# ---- the shared code ----------------------------------------------------------------------------------------------------------------
def test_regression_still_exports_everything_that_moved() -> None:
    pytest.importorskip("networkx")
    pytest.importorskip("graphify")
    from src.agents import regression, testrun

    for name in ("TestResult", "SuiteRun", "junit_test_id", "parse_junit", "execution_order", "PLUGIN_DIR", "run_pytest"):
        assert getattr(regression, name) is getattr(testrun, name)
    assert (testrun.PLUGIN_DIR / "br_lab_plugin.py").is_file()


def test_decision_d72_is_recorded_and_claude_md_points_to_it() -> None:
    entry = (ROOT / "docs" / "DECISIONS.md").read_text().split("### D-72:")[1]
    assert re.search(r"\*\*Decided by\*\*: Deepanshu", entry) and "**Revisit trigger**" in entry
    goals = (ROOT / "CLAUDE.md").read_text().split("## Explicit non-goals")[1].split("\n## ")[0]
    assert "D-72" in goals
