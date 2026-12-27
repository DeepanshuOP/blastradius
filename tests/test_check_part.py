"""`blastradius check` when only a part of the tests is run (D-75): what it says, and which tests it picks.

The right answers are in `tests/fixtures/check/part_expected.json`, written by hand before the code. The scenarios start at
once in a small pool, each a real project with its own processes; every test then reads its own.
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.check import project as pj
from src.check import related, runner
from tests.check_projects import FIXTURES, new_project, run_check, snapshot, user_python, write

EXPECTED = json.loads((FIXTURES / "part_expected.json").read_text())["scenarios"]
LISTS = ("broken", "already_broken", "unreliable", "removed_or_skipped", "cannot_tell", "fixed", "passes_only_because_edited",
         "edit_cannot_tell")
GOOD, BAD = "def add(a, b):\n    return a + b\n", "def add(a, b):\n    return a - b\n"
TEST_ADD = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def other(n: int, count: int = 8, seconds: float = 0) -> dict:
    """Test files that have nothing to do with the change, numbered from ``n``."""
    wait = f"import time\n\n\ndef test_other_{{0}}():\n    time.sleep({seconds})\n" if seconds else "def test_other_{0}():\n    assert True\n"
    return {f"tests/test_other_{i:02}.py": wait.format(i) for i in range(n, n + count)}


BASIC = {"calc.py": GOOD, "tests/test_calc.py": TEST_ADD, **other(1)}
# The break shows only in a test that shares no name with the changed code, last in the alphabet.
FAR = {**BASIC, "app.py": "import calc\n\n\ndef start():\n    return calc.add(2, 3)\n", "tests/test_calc.py": "def test_nothing():\n    pass\n"}
THROUGH = "import app\n\n\ndef test_through_app():\n    assert app.start() == 5\n"
del FAR["tests/test_other_08.py"]
FAR["tests/test_zzz.py"] = THROUGH
FLIPS = ("import tempfile\nfrom pathlib import Path\n\n\ndef sometimes():\n    f = Path(tempfile.gettempdir()) / 'runs'\n"
         "    n = int(f.read_text()) if f.exists() else 0\n    f.write_text(str(n + 1))\n    return n % 2 == 1\n")
# The slow test comes first in the file; both fit once on each side in 40 seconds, but not three times.
QUICK_AND_SLOW = ("import time\n\nfrom calc import add, sometimes\n\n\ndef test_slow():\n    time.sleep({0})\n    assert add(2, 3) == 5\n\n\n"
                  "def test_quick():\n    assert {1}\n")
STEADY = "\n\ndef sometimes():\n    return True\n"
SCENARIOS = {
    "time_to_repeat_one": ({**BASIC, "calc.py": GOOD + STEADY, "tests/test_calc.py": QUICK_AND_SLOW.format(8, "add(1, 1) == 2")},
                           {"calc.py": BAD + STEADY}, ["--related", "--total-timeout", "40"]),
    "the_one_repeated_is_unreliable": ({**BASIC, "calc.py": GOOD + STEADY, "tests/test_calc.py": QUICK_AND_SLOW.format(8, "sometimes()")},
                                       {"calc.py": FLIPS + "\n\n" + BAD}, ["--related", "--total-timeout", "40"]),
    "time_to_repeat_all": ({**BASIC, "calc.py": GOOD + STEADY, "tests/test_calc.py": QUICK_AND_SLOW.format(1, "add(1, 1) == 2")},
                           {"calc.py": BAD + STEADY}, ["--related"]),
    "related_break": (BASIC, {"calc.py": BAD}, ["--related"]),
    "nothing_related_broke": (BASIC, {"calc.py": GOOD + "\n"}, ["--related"]),
    "break_outside_the_part": (FAR, {"calc.py": BAD}, ["--related"]),
    "asked_for_that_file": (FAR, {"calc.py": BAD}, ["--related", "tests/test_zzz.py"]),
    "stops_after_linked_files": ({"calc.py": GOOD, "tests/test_calc.py": TEST_ADD, **other(1, 28), **{
        f"tests/test_uses_{i:02}.py": f"import calc\n\n\ndef test_uses_{i}():\n    assert calc.add(0, {i}) is not None\n" for i in range(11)}},
        {"calc.py": GOOD.replace("a + b", "b + a")}, ["--related"]),
    "edit_hides_the_break": (BASIC, {"calc.py": BAD, "tests/test_calc.py": TEST_ADD.replace(" == 5", "")}, ["--related"]),
    "harmless_test_edit": (BASIC, {"calc.py": GOOD + "\n", "tests/test_calc.py": TEST_ADD + "    assert add(0, 0) == 0\n"}, ["--related"]),
    "shared_file_edited": ({**BASIC, "tests/conftest.py": "X = 1\n"}, {"tests/conftest.py": "X = 2\n"}, ["--related"]),
    "test_file_deleted": (BASIC, {"calc.py": BAD, "tests/test_calc.py": None}, ["--related"]),
    "tests_taken_out_of_file": (BASIC, {"calc.py": BAD, "tests/test_calc.py": "# nothing here\n"}, ["--related"]),
    "test_file_moved": (BASIC, {"calc.py": GOOD + "\n", "tests/test_calc.py": None, "tests/test_sums.py": TEST_ADD}, ["--related"]),
    "test_file_cannot_load": (BASIC, {"calc.py": GOOD.replace("add", "plus")}, ["--related"]),
    "nothing_can_start": ({**BASIC, "tests/conftest.py": "import calc\n\ncalc.add(1, 1)\n"}, {"calc.py": GOOD.replace("add", "plus")}, ["--related"]),
    "already_failing": ({**BASIC, "tests/test_calc.py": TEST_ADD + "\n\ndef test_old_bug():\n    assert add(1, 1) == 3\n"}, {"calc.py": GOOD + "\n"}, ["--related"]),
    "flaky_related_test": (
        {**BASIC, "calc.py": "def sometimes():\n    return True\n", "tests/test_calc.py": "import calc\n\n\ndef test_sometimes():\n    assert calc.sometimes()\n"},
        {"calc.py": FLIPS}, ["--related"]),
    "everything_ran": ({"calc.py": GOOD, "tests/test_calc.py": TEST_ADD}, {"calc.py": GOOD + "\n"}, ["--related"]),
    "hanging_test": (
        {**BASIC, "waits.py": "import time\n\n\ndef wait():\n    pass\n",
         "tests/test_waits.py": "from waits import wait\n\n\ndef test_a():\n    pass\n\n\ndef test_b_waits():\n    wait()\n", "tests/test_other_08.py": ""},
        {"waits.py": "import time\n\n\ndef wait():\n    time.sleep(300)\n"}, ["--related", "--timeout", "8"]),
    "no_time_for_one_test": ({"calc.py": GOOD, "tests/test_calc.py": TEST_ADD.replace("    assert", "    import time\n    time.sleep(100)\n    assert"), **other(1, 8, 100)},
                             {"calc.py": BAD}, ["--related", "--total-timeout", "12"]),
    "whole_suite_tried_first": ({"calc.py": GOOD, "tests/test_zcalc.py": TEST_ADD, **other(1, 30, 3)}, {"calc.py": BAD}, ["--total-timeout", "75"]),
    "failure_seen_on_the_way": ({"calc.py": GOOD, "app.py": FAR["app.py"], "tests/test_aaa.py": THROUGH, **other(1, 30, 3)},
                                {"calc.py": BAD}, ["--total-timeout", "75"]),
}


@pytest.fixture(scope="module")
def answers(tmp_path_factory):
    root = tmp_path_factory.mktemp("part")
    python = user_python(root / "python")

    def run(name: str) -> dict:
        before, after, args = SCENARIOS[name]
        repo = new_project(root / name / "proj", before)
        write(repo, after)
        was = snapshot(repo)
        code, answer, err = run_check(repo, *args, tmp=root / name / "tmp", python=python)
        return {"code": code, "answer": answer, "err": err, "untouched": snapshot(repo) == was, "left": list((root / name / "tmp").glob("blastradius*"))}

    with ThreadPoolExecutor(min(8, os.cpu_count() or 2)) as pool:
        yield {name: pool.submit(run, name) for name in sorted(SCENARIOS, key=lambda n: "--total-timeout" not in SCENARIOS[n][2])}   # the long ones first


def test_every_expected_answer_has_a_scenario() -> None:
    assert SCENARIOS.keys() == EXPECTED.keys()


@pytest.mark.parametrize("name", list(EXPECTED))
def test_scenario(name: str, answers) -> None:
    want, got = EXPECTED[name], answers[name].result()
    answer = got["answer"]
    shown = json.dumps(answer, indent=1) + got["err"]
    assert answer["verdict"] == want["verdict"], shown
    for key in LISTS:
        assert sorted(c["name"] for c in answer[key]) == sorted(want.get(key, [])), f"{key}\n{shown}"
    if "ran" in want and want["ran"] is None:
        assert "part" not in answer, shown
    else:
        part = answer["part"]
        assert (part["tests"], part["ran"], part["of"]) == (want.get("tests", part["tests"]), want.get("ran", part["ran"]), want["of"]), shown
        assert part["ran"] < part["of"] or not part["of"], shown
        assert part["whole_suite_tried"] == want.get("tried", False), shown
    if "reason" in want:
        assert answer["reasons"] == [want["reason"]], shown
    if "reason_contains" in want:
        assert any(want["reason_contains"] in r for r in answer["reasons"]), shown
    if "edits" in want:
        assert {e["file"]: e["result"] for e in answer["test_edits"]} == want["edits"], shown
    assert got["untouched"] and got["left"] == []


def test_the_first_run_stops_only_when_the_answer_could_not_change_any_more(monkeypatch) -> None:
    """Whatever the time a suite needs: if it is still running when it is cut off, waiting for its end would not have helped."""
    clock = [0.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    for new_file, share in ((False, 5 / 9), (True, 2 / 3)):
        check = object.__new__(runner.Check)
        check.cmp = type("Cmp", (), {"changed": {"calc.py": "M", **({"odd_name.py": "A"} if new_file else {})}})()
        check.group, check.listing, check.deadline = None, False, 120.0
        assert check._share_of_the_first_run() == share
        for copying in (0, 1, 9):
            limit = (120 - copying) * share
            for seconds in (limit + 0.001, limit + 5, 110):
                clock[0], check.now = copying + seconds, [runner.Run(seconds=seconds, ended=True)]
                assert check._cannot_fit()


# ---- which tests are picked -----------------------------------------------------------------------------------------------
def ranked(tmp_path: Path, before: dict, after: dict, **more) -> list[tuple[str, bool]]:
    repo = new_project(tmp_path / "proj", before)
    write(repo, after)
    cmp = pj.compare(repo)
    (tmp_path / "area").mkdir()
    copies = pj.make_copies(cmp, tmp_path / "area")
    files = {p for side in (copies.old, copies.new) for f in side.rglob("test_*.py") if (p := f.relative_to(side).as_posix())}
    return [(Path(f).name, link) for f, link in related.order(files, cmp, copies, **more)]


SHOP = {"shop/__init__.py": "", "shop/_cart.py": "LIMIT = 9\n\n\nclass Cart:\n    def total(self, rate):\n        return rate\n\n    def empty(self):\n        return 0\n",
        "tests/test_cart.py": "def test_a():\n    pass\n", "tests/test_bill.py": "from shop import Cart\n\n\ndef test_b():\n    Cart().total(3)\n",
        "tests/test_rate.py": "def test_c():\n    rate = 3\n", "tests/test_x.py": "def test_x():\n    pass\n", "tests/test_y.py": "def test_y():\n    LIMIT = 3\n"}


def test_a_name_then_a_use_then_shared_words(tmp_path) -> None:
    got = ranked(tmp_path, SHOP, {"shop/_cart.py": SHOP["shop/_cart.py"].replace("return rate", "return rate + 1"), "tests/test_x.py": "def test_x():\n    assert True\n"})
    assert got == [("test_x.py", True), ("test_cart.py", True), ("test_bill.py", True), ("test_rate.py", False), ("test_y.py", False)]


def test_a_changed_constant_is_a_name(tmp_path) -> None:
    got = ranked(tmp_path, SHOP, {"shop/_cart.py": SHOP["shop/_cart.py"].replace("9", "8")})
    assert got[:2] == [("test_cart.py", True), ("test_y.py", True)] and not any(link for _, link in got[2:])


def test_a_name_that_most_tests_use_is_no_link(tmp_path) -> None:
    users = {f"tests/test_{c}.py": "from calc import add\n" for c in "abc"}
    got = ranked(tmp_path, {"calc.py": GOOD, **users, "tests/test_d.py": ""}, {"calc.py": BAD})
    assert not any(link for _, link in got)


def test_what_was_asked_for_and_what_already_failed_go_first(tmp_path) -> None:
    got = ranked(tmp_path, SHOP, {"shop/_cart.py": SHOP["shop/_cart.py"].replace("9", "8")}, first=["tests/test_rate.py", "tests/gone.py"], failed={"tests/test_bill.py"})
    assert [f for f, _ in got] == ["test_rate.py", "test_bill.py", "test_cart.py", "test_y.py", "test_x.py"]


@pytest.mark.parametrize("text", ["def broken(:\n", "\x00\x01", "{\"a\": 1}\n", ""])
def test_a_file_that_is_not_python_is_no_problem(tmp_path, text) -> None:
    assert len(ranked(tmp_path, SHOP, {"shop/_cart.py": text, "data.json": text})) == 5
