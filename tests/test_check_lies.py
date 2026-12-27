"""Every way `blastradius check` could silently lie, as a real project with a real git history.

The right answers are in `tests/fixtures/check/lies_expected.json`, written by hand before the command existed, and
the other `*_expected.json` files, written by hand after a review and before what it found was fixed. All
scenarios start at once in a small pool (each is its own processes in its own folder); every test then reads its own.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.check_projects import FIXTURES, commit, git, new_project, run_check, site_packages, snapshot, user_python, write

EXPECTED = json.loads((FIXTURES / "lies_expected.json").read_text())["scenarios"]
EXPECTED |= json.loads((FIXTURES / "review_expected.json").read_text())["scenarios"]
EXPECTED |= json.loads((FIXTURES / "later_expected.json").read_text())["scenarios"]
EXPECTED |= json.loads((FIXTURES / "second_review_expected.json").read_text())["scenarios"]
EXPECTED |= json.loads((FIXTURES / "third_review_expected.json").read_text())["scenarios"]
EXPECTED |= json.loads((FIXTURES / "edited_expected.json").read_text())["scenarios"]
LISTS = ("broken", "already_broken", "unreliable", "removed_or_skipped", "cannot_tell", "fixed", "passes_only_because_edited",
         "edit_cannot_tell")
SCENARIOS = {}

GOOD, BAD = "def add(a, b):\n    return a + b\n", "def add(a, b):\n    return a - b\n"
TEST_ADD = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
FINE = "def test_fine():\n    assert True\n"
BASIC = {"calc.py": GOOD, "tests/test_calc.py": TEST_ADD, "tests/test_fine.py": FINE}
OLD_BUG = "def test_old_bug():\n    assert 1 == 2\n"


def scenario(fn):
    """Register a builder: it gets an empty folder and returns `run_check` arguments (`repo` first)."""
    SCENARIOS[fn.__name__] = fn
    return fn


def changed(folder: Path, after: dict, before: dict | None = None, **extra) -> dict:
    """A project whose working tree differs from its only commit."""
    repo = new_project(folder / "proj", before if before is not None else BASIC)
    write(repo, after)
    return {"repo": repo, **extra}


# ---- the old run must not see the new code -----------------------------------------------------------------------
def install(python: Path, project: Path, kind: str) -> None:
    """Put the files of a real editable install (checked in as fixtures) into a virtualenv."""
    for src in (FIXTURES / "editable" / kind).rglob("*"):
        if src.is_file():
            dst = site_packages(python) / src.relative_to(FIXTURES / "editable" / kind)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(src.read_text().replace("{PROJECT}", str(project)))


def _packaged(folder: Path, code_dir: str, package_dir: str) -> Path:
    setup = f"from setuptools import setup\nsetup(name='calcproj', version='1', package_dir={package_dir}, packages=['calcpkg'])\n"
    repo = new_project(folder / "proj", {f"{code_dir}/__init__.py": GOOD, "setup.py": setup, "tests/test_fine.py": FINE,
                                         "tests/test_calc.py": TEST_ADD.replace("from calc ", "from calcpkg ")})
    write(repo, {f"{code_dir}/__init__.py": BAD})
    return repo


@scenario
def editable_src_layout(folder):
    repo, python = _packaged(folder, "src/calcpkg", "{'': 'src'}"), user_python(folder / "py")
    install(python, repo, "src_layout")
    return {"repo": repo, "python": python}


@scenario
def editable_remapped_folder(folder):
    repo, python = _packaged(folder, "code_here", "{'calcpkg': 'code_here'}"), user_python(folder / "py")
    install(python, repo, "remapped")
    return {"repo": repo, "python": python}


@scenario
def installed_copy_remapped(folder):
    """Not editable: the tests import an installed copy, so they never see any change at all."""
    repo, python = _packaged(folder, "code_here", "{'calcpkg': 'code_here'}"), user_python(folder / "py")
    write(site_packages(python), {
        "calcpkg/__init__.py": GOOD, "calcproj-1.dist-info/METADATA": "Metadata-Version: 2.1\nName: calcproj\nVersion: 1\n",
        "calcproj-1.dist-info/RECORD": "calcpkg/__init__.py,,\ncalcproj-1.dist-info/METADATA,,\n"})
    return {"repo": repo, "python": python}


@scenario
def package_called_src(folder):
    test = ("import importlib.util\n\nfrom src.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\n"
            "def test_only_my_own_src_is_importable():\n    assert importlib.util.find_spec('src.check') is None\n"
            "    assert importlib.util.find_spec('src.agents') is None\n")
    return changed(folder, {"src/calc.py": BAD}, {"src/__init__.py": "", "src/calc.py": GOOD, "tests/test_calc.py": test})


# ---- files the copy lacks ----------------------------------------------------------------------------------------
@scenario
def env_file_needed(folder):
    test = "from pathlib import Path\n\n\ndef test_env():\n    assert Path('.env').read_text() == 'MODE=test'\n"
    return changed(folder, {"calc.py": BAD, ".env": "MODE=test"}, {**BASIC, "tests/test_env.py": test})


@scenario
def untracked_file_needed(folder):
    test = ("from pathlib import Path\n\nfrom calc import add\n\n\ndef test_reads_local_file():\n"
            "    assert int(Path('local.txt').read_text()) == add(2, 3)\n")
    return changed(folder, {"calc.py": BAD, "local.txt": "5"},
                   {"calc.py": GOOD, "tests/test_local.py": test, "tests/test_fine.py": FINE})


@scenario
def untracked_python_needed(folder):
    test = ("from calc import add\n\n\ndef test_reads_local_module():\n    import local_settings\n"
            "    assert local_settings.FIVE == add(2, 3)\n")
    return changed(folder, {"calc.py": BAD, "local_settings.py": "FIVE = 5\n"},
                   {"calc.py": GOOD, "tests/test_local.py": test, "tests/test_fine.py": FINE})


def _toml(deps: str, options: str = "") -> str:
    return f'[project]\nname = "calc"\nversion = "1"\ndependencies = [{deps}]\n\n[tool.pytest.ini_options]\n{options}\n'


@scenario
def dependencies_changed(folder):
    return changed(folder, {"pyproject.toml": _toml('"requests>=2"')},
                   {**BASIC, "tests/test_old.py": OLD_BUG, "pyproject.toml": _toml("")})


@scenario
def only_tool_settings_changed(folder):
    return changed(folder, {"pyproject.toml": _toml("", 'testpaths = ["tests"]')},
                   {**BASIC, "tests/test_old.py": OLD_BUG, "pyproject.toml": _toml("")})


# ---- runs that stop, crash or don't start -------------------------------------------------------------------------
WAITS = "import time\n\n\ndef wait():\n    {}\n"
ORDERED = ("from calc import add\nfrom waits import wait\n\n\ndef test_a_adds():\n    assert add(2, 3) == 5\n\n\n"
           "def test_b_waits():\n    wait()\n\n\ndef test_c_last():\n    assert True\n")


@scenario
def hang(folder):
    return changed(folder, {"waits.py": WAITS.format("time.sleep(300)")},
                   {"calc.py": GOOD, "waits.py": WAITS.format("pass"), "tests/test_x.py": ORDERED}, args=["--timeout", "8"])


@scenario
def hang_after_a_real_break(folder):
    return changed(folder, {"calc.py": BAD, "waits.py": WAITS.format("time.sleep(300)")},
                   {"calc.py": GOOD, "waits.py": WAITS.format("pass"), "tests/test_x.py": ORDERED}, args=["--timeout", "8"])


@scenario
def total_time_runs_out(folder):
    """The only test that could find the break never gets that far, so the answer doesn't depend on the computer's speed."""
    slow = TEST_ADD.replace("from calc", "import time\n\nfrom calc").replace("    assert", "    time.sleep(300)\n    assert")
    return changed(folder, {"calc.py": BAD}, {**BASIC, "tests/test_calc.py": slow}, args=["--total-timeout", "6"])


@scenario
def crash_with_exit_code_zero(folder):
    test = "import calc\n\n\ndef test_a():\n    pass\n\n\ndef test_b_exits():\n    calc.stop()\n\n\ndef test_c():\n    pass\n"
    return changed(folder, {"calc.py": "import os\n\n\ndef stop():\n    os._exit(0)\n"},
                   {"calc.py": "def stop():\n    pass\n", "tests/test_x.py": test})


@scenario
def file_does_not_load(folder):
    return changed(folder, {"calc.py": "def plus(a, b):\n    return a + b\n"})


@scenario
def file_never_loaded(folder):
    return changed(folder, {"README": "hi"}, {**BASIC, "tests/test_bad.py": "import not_there_at_all\n"})


@scenario
def suite_does_not_start(folder):
    return changed(folder, {"calc.py": "oops = \n"}, {**BASIC, "conftest.py": "import calc\n"})


@scenario
def suite_never_started(folder):
    return changed(folder, {"calc.py": BAD}, {**BASIC, "conftest.py": "import not_there_at_all\n"})


@scenario
def everything_fails_both_sides(folder):
    return changed(folder, {"calc.py": BAD}, {"calc.py": GOOD, "tests/test_x.py": OLD_BUG})


@scenario
def no_tests(folder):
    return changed(folder, {"calc.py": BAD}, {"calc.py": GOOD})


@scenario
def all_skipped(folder):
    return changed(folder, {"calc.py": BAD}, {"calc.py": GOOD, "tests/test_x.py": "import pytest\n\n\n@pytest.mark.skip\n" + TEST_ADD.split("\n\n\n")[1]})


# ---- nothing to compare with ---------------------------------------------------------------------------------------
@scenario
def not_a_git_project(folder):
    write(folder / "proj", BASIC)
    return {"repo": folder / "proj"}


@scenario
def no_commits(folder):
    write(folder / "proj", BASIC)
    git(folder / "proj", "init", "--quiet")
    return {"repo": folder / "proj"}


@scenario
def nothing_changed(folder):
    return {"repo": new_project(folder / "proj", BASIC)}


@scenario
def branch_without_main(folder):
    repo = new_project(folder / "proj", BASIC, branch="work")
    write(repo, {"calc.py": BAD})
    return {"repo": repo}


@scenario
def submodule(folder):
    return changed(folder, {"calc.py": BAD}, {**BASIC, ".gitmodules": '[submodule "x"]\n\tpath = x\n\turl = ./x\n'})


@scenario
def git_lfs(folder):
    return changed(folder, {"calc.py": BAD}, {**BASIC, ".gitattributes": "*.bin filter=lfs diff=lfs merge=lfs -text\n"})


@scenario
def compiled_source_changed(folder):
    return changed(folder, {"fast.c": "int x = 2;\n"}, {**BASIC, "fast.c": "int x = 1;\n"})


@scenario
def file_added_during_check(folder):
    real = folder / "proj" / "made_by_a_test.txt"
    test = f"import subprocess\n\n\ndef test_writes():\n    subprocess.run(['touch', {str(real)!r}], check=True)\n"
    return changed(folder, {"calc.py": GOOD + "\n"}, {**BASIC, "tests/test_w.py": test}, may_change=True)


# ---- one failure hiding behind another -----------------------------------------------------------------------------
@scenario
def breaks_only_alongside_others(folder):
    code = "seen = []\n\n\ndef remember(x):\n    {}\n"
    return changed(folder, {"calc.py": code.format("seen.append(x)")},
                   {"calc.py": code.format("pass"), "tests/test_a.py": "import calc\n\n\ndef test_a_writes():\n    calc.remember(1)\n",
                    "tests/test_b.py": "import calc\n\n\ndef test_b_reads():\n    assert calc.seen == []\n"})


@scenario
def failure_hidden_by_shared_name(folder):
    shared = "from calc import VALUES\n\n\nclass Shared:\n    def test_shared(self):\n        assert VALUES[self.key] == 1\n"
    test = "from shared import Shared\n\n\nclass TestA(Shared):\n    key = 'a'\n\n\nclass TestB(Shared):\n    key = 'b'\n"
    return changed(folder, {"calc.py": "VALUES = {'a': 0, 'b': 0}\n"},
                   {"calc.py": "VALUES = {'a': 0, 'b': 1}\n", "tests/shared.py": shared, "tests/test_x.py": test, "tests/test_fine.py": FINE})


@scenario
def failure_hidden_by_subtest(folder):
    test = ("from calc import VALUES\n\n\ndef test_many(subtests):\n    for n in (1, 2):\n"
            "        with subtests.test(n=n):\n            assert VALUES[n] == n\n")
    return changed(folder, {"calc.py": "VALUES = {1: 0, 2: 0}\n"},
                   {"calc.py": "VALUES = {1: 0, 2: 2}\n", "tests/test_x.py": test, "tests/test_fine.py": FINE})


@scenario
def teardown_fails(folder):
    test = ("import pytest\n\nfrom calc import add\n\n\n@pytest.fixture\ndef cleanup():\n    yield\n    assert add(2, 3) == 5\n\n\n"
            "def test_with_cleanup(cleanup):\n    assert True\n")
    return changed(folder, {"calc.py": BAD}, {"calc.py": GOOD, "tests/test_x.py": test, "tests/test_fine.py": FINE})


@scenario
def marked_expected_to_fail(folder):
    return changed(folder, {"calc.py": BAD, "tests/test_calc.py": "import pytest\n\n" + TEST_ADD.replace("def test", "@pytest.mark.xfail\ndef test")})


@scenario
def unexpected_pass(folder):
    marked = "import pytest\n\n" + TEST_ADD.replace("def test", "@pytest.mark.xfail(strict={})\ndef test")
    return changed(folder, {"README": "hi"}, {**BASIC, "tests/test_calc.py": marked.format(False), "tests/test_strict.py": marked.format(True)})


@scenario
def fixed_by_change(folder):
    return changed(folder, {"calc.py": GOOD}, {**BASIC, "calc.py": BAD})


@scenario
def failing_test_deleted(folder):
    return changed(folder, {"tests/test_calc.py": TEST_ADD}, {**BASIC, "tests/test_calc.py": TEST_ADD + "\n\n" + OLD_BUG})


COUNTS = ("import tempfile\nfrom pathlib import Path\n\n\ndef works():\n    f = Path(tempfile.gettempdir()) / 'count'\n"
          "    n = int(f.read_text()) + 1 if f.exists() else 1\n    f.write_text(str(n))\n    return n % 2 == 0\n")


@scenario
def newly_unreliable(folder):
    return changed(folder, {"calc.py": COUNTS}, {"calc.py": "def works():\n    return True\n", "tests/test_fine.py": FINE,
                                                 "tests/test_x.py": "import calc\n\n\ndef test_sometimes():\n    assert calc.works()\n"})


@scenario
def good_change(folder):
    return changed(folder, {"calc.py": "def add(a, b):\n    return b + a\n"})


# ---- edited tests --------------------------------------------------------------------------------------------------
@scenario
def weakened_test(folder):
    return changed(folder, {"calc.py": BAD, "tests/test_calc.py": TEST_ADD.replace(" == 5", "")})


@scenario
def edited_helper_and_snapshot(folder):
    extra = {"conftest.py": "", "tests/helpers.py": "X = 1\n", "tests/data/snapshot.txt": "a\n"}
    return changed(folder, {k: v + "# edited\n" for k, v in extra.items()}, {**BASIC, **extra})


@scenario
def new_test_file_is_not_edited(folder):
    return changed(folder, {"tests/test_new.py": FINE.replace("fine", "new")})


# ---- what is compared with what --------------------------------------------------------------------------------------
@scenario
def break_already_committed(folder):
    repo = new_project(folder / "proj", BASIC)
    write(repo, {"calc.py": BAD})
    commit(repo)
    write(repo, {"README": "unrelated"})
    return {"repo": repo}


@scenario
def break_committed_with_base(folder):
    return {**break_already_committed(folder), "args": ["--base", "HEAD~1"]}


def _with_origin(folder: Path, main: str = "main") -> Path:
    repo = new_project(folder / "proj", BASIC, branch=main)
    git(folder, "init", "--quiet", "--bare", f"--initial-branch={main}", "origin.git")
    git(repo, "remote", "add", "origin", str(folder / "origin.git"))
    git(repo, "push", "--quiet", "origin", main)
    return repo


@scenario
def ahead_of_origin(folder):
    repo = _with_origin(folder)
    write(repo, {"calc.py": BAD})
    commit(repo)
    write(repo, {"README": "unrelated"})
    return {"repo": repo}


@scenario
def level_with_origin(folder):
    repo = ahead_of_origin(folder)["repo"]
    git(repo, "push", "--quiet", "origin", "main")
    return {"repo": repo}


@scenario
def clean_main_ahead_of_origin(folder):
    repo = ahead_of_origin(folder)["repo"]
    commit(repo)
    return {"repo": repo}


@scenario
def branch_with_committed_break(folder):
    repo = new_project(folder / "proj", BASIC)
    git(repo, "checkout", "--quiet", "-b", "feature")
    write(repo, {"calc.py": BAD})
    commit(repo)
    write(repo, {"README": "unrelated"})
    return {"repo": repo}


@scenario
def main_named_by_origin_head(folder):
    repo = _with_origin(folder, "trunk")
    git(repo, "remote", "set-head", "origin", "trunk")
    git(repo, "checkout", "--quiet", "-b", "main")       # a decoy: this branch is called main and is not the main branch
    write(repo, {"calc.py": BAD})
    commit(repo)
    return {"repo": repo}


@scenario
def detached_with_edits(folder):
    repo = new_project(folder / "proj", BASIC)
    commit(repo, "second")
    git(repo, "checkout", "--quiet", "--detach")
    write(repo, {"calc.py": BAD})
    return {"repo": repo}


@scenario
def id_changes_every_run(folder):
    test = "import uuid\n\nimport pytest\n\n\n@pytest.mark.parametrize('x', [1, 2], ids=lambda _: uuid.uuid4().hex)\ndef test_random(x):\n    assert x\n"
    return changed(folder, {"calc.py": GOOD + "\n"}, {**BASIC, "tests/test_r.py": test})


# ---- the write guard -------------------------------------------------------------------------------------------------
def _saves(folder: Path) -> str:
    return f"def save():\n    with open({str(folder / 'proj' / 'out.txt')!r}, 'w') as f:\n        f.write('x')\n"


TEST_SAVES = "import calc\n\n\ndef test_writes_home():\n    calc.save()\n"


@scenario
def blocked_write_fails_both(folder):
    return changed(folder, {"README": "hi"}, {"calc.py": _saves(folder), "tests/test_x.py": TEST_SAVES, "tests/test_fine.py": FINE})


@scenario
def blocked_write_fails_now(folder):
    return changed(folder, {"calc.py": _saves(folder)},
                   {"calc.py": "def save():\n    pass\n", "tests/test_x.py": TEST_SAVES, "tests/test_fine.py": FINE})


@scenario
def mocked_open(folder):
    test = ("from unittest import mock\n\n\ndef test_mock():\n    with mock.patch('builtins.open', mock.mock_open(read_data='x')) as m:\n"
            "        assert open('/nowhere', 'w').read() == 'x'\n    m.assert_called_once_with('/nowhere', 'w')\n")
    return changed(folder, {"calc.py": GOOD + "\n"}, {**BASIC, "tests/test_m.py": test})


# ---- Python and platform -----------------------------------------------------------------------------------------------
@scenario
def own_python_rejected(folder):
    tools = folder / "bin"
    tools.mkdir()
    (tools / "git").symlink_to(shutil.which("git"))
    path = os.pathsep.join([str(Path(sys.executable).parent), str(tools)])
    return changed(folder, {"calc.py": BAD}, python=None, env={"PATH": path, "VIRTUAL_ENV": sys.prefix, "CONDA_PREFIX": ""})


@scenario
def windows(folder):
    return changed(folder, {"calc.py": BAD}, prelude="sys.platform = 'win32'")


# ---- pytest settings of the project --------------------------------------------------------------------------------------
THREE = ("from calc import add\n\n\ndef test_a_old_bug():\n    assert 1 == 2\n\n\ndef test_m_fine():\n    assert True\n\n\n"
         "def test_z_new_break():\n    assert add(2, 3) == 5\n")


def _setting(options: str):
    def build(folder):
        return changed(folder, {"calc.py": BAD}, {"calc.py": GOOD, "tests/test_x.py": THREE,
                                                  "pytest.ini": f"[pytest]\naddopts = {options}\n"})
    return build


SCENARIOS |= {"stops_at_first_failure": _setting("-x"), "setting_lf": _setting("--lf"), "setting_ff": _setting("--ff"),
              "setting_sw": _setting("--sw"), "setting_xdist": _setting("-n 2 --dist loadfile")}


@scenario
def setting_coverage_limit(folder):
    return changed(folder, {"calc.py": GOOD + "\n\ndef unused():\n    return 1\n"},
                   {**BASIC, "pytest.ini": "[pytest]\naddopts = --cov=calc --cov-fail-under=100\n"})


@scenario
def setting_reruns_mark(folder):
    test = "import pytest\n\nimport calc\n\n\n@pytest.mark.flaky(reruns=2)\ndef test_needs_rerun():\n    assert calc.works()\n"
    return changed(folder, {"calc.py": COUNTS}, {"calc.py": "def works():\n    return True\n", "tests/test_x.py": test,
                                                 "tests/test_fine.py": FINE})


NEED_PLUGIN = {"setting_xdist": "xdist", "setting_coverage_limit": "pytest_cov", "setting_reruns_mark": "pytest_rerunfailures"}
# These plugins are not dependencies of this repository. Point this at a Python that has them to run the three tests.
PLUGIN_PYTHON = os.environ.get("BR_CHECK_PLUGIN_PYTHON")


# ---- found by a review of the first version ----------------------------------------------------------------------------------
@scenario
def subtest_vanishes(folder):
    test = ("from calc import VALUES\n\n\ndef test_many(subtests):\n    for n in VALUES:\n"
            "        with subtests.test(n=n):\n            assert VALUES[n] == n\n")
    return changed(folder, {"calc.py": "VALUES = {1: 0}\n"},
                   {"calc.py": "VALUES = {1: 0, 2: 2}\n", "tests/test_x.py": test, "tests/test_fine.py": FINE})


def _child(folder: Path, kind: str, call: str, body: str = "subprocess.run({}, check=True)", **more: str) -> dict:
    """A project tested only through a child process, with a real editable install."""
    code_dir, package_dir = {"src_layout": ("src/calcpkg", "{'': 'src'}"), "remapped": ("code_here", "{'calcpkg': 'code_here'}")}[kind]
    repo, python = _packaged(folder, code_dir, package_dir), user_python(folder / "py")
    test = (f"import os\nimport subprocess\nimport sys\n\nCODE = 'from calcpkg import add; assert add(2, 3) == 5'\n\n\n"
            f"def test_cli(tmp_path):\n    {body.format(call)}\n")
    git(repo, "stash", "--quiet")
    write(repo, {"tests/test_calc.py": test, **more})
    commit(repo, "test through the command line")
    git(repo, "stash", "pop", "--quiet")
    install(python, repo, kind)
    return {"repo": repo, "python": python}


@scenario
def child_process(folder):
    return _child(folder, "src_layout", "[sys.executable, '-c', CODE]")


@scenario
def child_process_remapped(folder):
    return _child(folder, "remapped", "[sys.executable, '-c', CODE]")


@scenario
def child_process_with_own_env(folder):
    return _child(folder, "src_layout", "[sys.executable, '-c', CODE], env={'PATH': os.environ['PATH']}")


@scenario
def child_process_isolated(folder):
    return _child(folder, "src_layout", "[sys.executable, '-I', '-c', CODE]")


@scenario
def child_process_blocked_write(folder):
    test = ("import subprocess\nimport sys\n\n\ndef test_child_writes_home():\n    subprocess.run([sys.executable, '-c', "
            f"'import sys; open(sys.argv[1], \"w\").close()', {str(folder / 'proj' / 'out.txt')!r}], check=True)\n")
    return changed(folder, {"calc.py": GOOD + "\n"}, {**BASIC, "tests/test_w.py": test})


@scenario
def staged_file_needed(folder):
    spec = untracked_file_needed(folder)
    git(spec["repo"], "add", "local.txt")
    return spec


@scenario
def untracked_conftest_needed(folder):
    fixture = "import pytest\n\n\n@pytest.fixture\ndef five():\n    return 5\n"
    test = "from calc import add\n\n\ndef test_uses_fixture(five):\n    assert add(2, 3) == five\n"
    return changed(folder, {"calc.py": BAD, "conftest.py": fixture},
                   {"calc.py": GOOD, "tests/test_x.py": test, "tests/test_fine.py": FINE})


@scenario
def link_in_ignored_folder(folder):
    test = ("from pathlib import Path\n\nfrom calc import add\n\n\ndef test_reads_linked_data():\n"
            "    assert int(Path('data/current/five.txt').read_text()) == add(2, 3)\n")
    spec = changed(folder, {"calc.py": BAD, "data/v1/five.txt": "5"},
                   {".gitignore": "data/\n", "calc.py": GOOD, "tests/test_x.py": test, "tests/test_fine.py": FINE})
    (spec["repo"] / "data" / "current").symlink_to("v1")
    return spec


@scenario
def started_in_a_subfolder(folder):
    return changed(folder, {"calc.py": BAD}, {**BASIC, "backend/pyproject.toml": "", "backend/tests/test_b.py": FINE}, cwd="backend")


@scenario
def worktree_with_main_env(folder):
    main = _packaged(folder, "src/calcpkg", "{'': 'src'}")
    git(main, "checkout", "--quiet", "--", ".")
    python = user_python(main / ".venv")
    install(python, main, "src_layout")
    write(site_packages(python), {"a_dependency.py": ""})      # like pytest itself in a real one: inside the main checkout
    write(main, {"tests/test_dep.py": "def test_dep():\n    import a_dependency\n"})
    commit(main)
    git(main, "worktree", "add", "--quiet", "-b", "feature", str(folder / "tree"))
    write(folder / "tree", {"src/calcpkg/__init__.py": BAD})
    return {"repo": folder / "tree", "python": None}


@scenario
def module_named_like_stdlib(folder):
    return changed(folder, {"calc.py": BAD}, {**BASIC, "types.py": "X = 1\n", "secrets.py": "Y = 1\n"})


# ---- the open points after the first version ---------------------------------------------------------------------------------
@scenario
def real_break_then_time_runs_out(folder):
    """The break is clear after the short repeats. A flaky test then starts whole-suite reruns, where another test hangs."""
    hangs_from_third_run = ("import tempfile\nimport time\nfrom pathlib import Path\n\n\ndef test_z_hangs_later():\n"
                            "    f = Path(tempfile.gettempdir()) / 'runs'\n    n = int(f.read_text()) + 1 if f.exists() else 1\n"
                            "    f.write_text(str(n))\n    if n > 2:\n        time.sleep(300)\n")
    flaky = "import sometimes\n\n\ndef test_sometimes():\n    assert sometimes.works()\n"
    return changed(folder, {"calc.py": BAD, "sometimes.py": COUNTS},
                   {**BASIC, "sometimes.py": "def works():\n    return True\n", "tests/test_flaky.py": flaky,
                    "tests/test_z.py": hangs_from_third_run}, args=["--total-timeout", "30"])


@scenario
def old_breaks_of_every_kind(folder):
    """Four things failed before; one of them is skipped now, so only three still fail."""
    skipped = "def test_skipped_now():\n    assert 1 == 2\n"
    return changed(folder, {"tests/test_s.py": "import pytest\n\n\n@pytest.mark.skip\n" + skipped},
                   {**BASIC, "tests/test_s.py": skipped, "tests/test_bad.py": "import not_there_at_all\n",
                    "tests/test_old.py": OLD_BUG + "\n\ndef test_older_bug():\n    assert 1 == 3\n"})


# ---- found by a second review, which ran code ---------------------------------------------------------------------------------
SHELL = "f'{}{{sys.executable}} {} \"{{CODE}}\"', shell=True"


@scenario
def shell_child_isolated(folder):
    return _child(folder, "src_layout", SHELL.format("", "-I -B -c"))


@scenario
def shell_child_without_path(folder):
    return _child(folder, "src_layout", SHELL.format("PYTHONPATH= ", "-B -c"))


@scenario
def system_child_isolated(folder):
    return _child(folder, "src_layout", "f'{sys.executable} -I -B -c \"{CODE}\"'", "assert os.system({}) == 0")


@scenario
def spawned_child_isolated(folder):
    return _child(folder, "src_layout", "sys.executable, [sys.executable, '-I', '-B', '-c', CODE], os.environ",
                  "assert os.waitpid(os.posix_spawn({}), 0)[1] == 0")


@scenario
def env_command_clears_path(folder):
    return _child(folder, "src_layout", "['env', '-u', 'PYTHONPATH', sys.executable, '-B', '-c', CODE]")


@scenario
def shell_child_adds_to_path(folder):
    return _child(folder, "src_layout", SHELL.format("echo x | grep -E x && PYTHONPATH=extra:$PYTHONPATH ", "-c"))


@scenario
def child_with_warning_flag(folder):
    return _child(folder, "src_layout", "[sys.executable, '-Werror::ImportWarning', '-W', 'error::EncodingWarning', '-c', CODE]")


@scenario
def own_env_for_another_program(folder):
    """A program that is not Python but sits in the environment's bin folder, as with a Python in /usr."""
    repo, python = _packaged(folder, "src/calcpkg", "{'': 'src'}"), user_python(folder / "py")
    install(python, repo, "src_layout")
    (python.parent / "tool").symlink_to(shutil.which("true"))
    write(repo, {"tests/test_tool.py": "import subprocess\n\n\ndef test_tool():\n    "
                                       f"subprocess.run([{str(python.parent / 'tool')!r}], env={{'A': '1'}}, check=True)\n"})
    return {"repo": repo, "python": python}


READS_SHARED = "from pathlib import Path\n\nfrom calc import add\n\n\ndef test_reads_shared():\n    assert add(2, 3) == int({}.read_text())\n"


def _outside(folder: Path, path: str, ignore: str) -> dict:
    write(folder / "shared", {"five.txt": "5"})
    repo = new_project(folder / "proj", {"calc.py": GOOD, "tests/test_x.py": READS_SHARED.format(path), "tests/test_fine.py": FINE,
                                         ".gitignore": ignore})
    (repo / "data").symlink_to("../shared")
    if not ignore:
        commit(repo)
    write(repo, {"calc.py": BAD})
    return {"repo": repo}


@scenario
def ignored_link_leads_outside(folder):
    return _outside(folder, "Path('data/five.txt')", "data\n")


@scenario
def tracked_link_leads_outside(folder):
    return _outside(folder, "Path('data/five.txt')", "")


@scenario
def path_leads_outside(folder):
    return _outside(folder, "(Path(__file__).parents[2] / 'shared' / 'five.txt')", "data\n")


@scenario
def link_back_to_a_changed_file(folder):
    """An ignored link names the real project's file by its full path."""
    test = "from pathlib import Path\n\n\ndef test_linked():\n    assert Path('here.txt').read_text() == 'good'\n"
    spec = changed(folder, {"config.txt": "bad"}, {**BASIC, ".gitignore": "here.txt\n", "config.txt": "good", "tests/test_l.py": test})
    (spec["repo"] / "here.txt").symlink_to(spec["repo"] / "config.txt")
    return spec


@scenario
def child_checks_its_imports(folder):
    code = "import sys; loaded = set(sys.modules); import calc; assert not {'json', 're', 'enum', 'errno', 'atexit', 'importlib.util'} & loaded; assert calc.add(2, 3) == 5"
    test = f"import subprocess\nimport sys\n\n\ndef test_child():\n    subprocess.run([sys.executable, '-c', {code!r}], check=True)\n"
    return changed(folder, {"calc.py": BAD}, {"calc.py": GOOD, "tests/test_c.py": test, "tests/test_fine.py": FINE})


@scenario
def old_subtests_are_one_test(folder):
    test = "def test_many(subtests):\n    for n in (1, 2, 3):\n        with subtests.test(n=n):\n            assert n == 0\n"
    return changed(folder, {"calc.py": GOOD + "\n"}, {**BASIC, "tests/test_s.py": test})


@scenario
def new_conftest_needs_new_code(folder):
    return changed(folder, {"calc.py": GOOD + "\n\ndef sub(a, b):\n    return a - b\n", "tests/conftest.py": "from calc import sub\n"},
                   {**BASIC, "tests/test_old.py": OLD_BUG})


@scenario
def new_files_run_times_out(folder):
    """The old failure hangs from its 7th run on, which is the one that tries the new files on the old code."""
    test = ("import tempfile\nimport time\nfrom pathlib import Path\n\n\ndef test_old_bug():\n"
            "    f = Path(tempfile.gettempdir()) / 'runs'\n    n = int(f.read_text()) + 1 if f.exists() else 1\n"
            "    f.write_text(str(n))\n    if n > 6:\n        time.sleep(300)\n    assert 1 == 2\n")
    return changed(folder, {"new_file.py": "X = 1\n"}, {**BASIC, "tests/test_old.py": test}, args=["--total-timeout", "25"])


@scenario
def subtest_named_after_a_path(folder):
    test = ("import os\n\n\ndef test_paths(subtests, tmp_path):\n    for p in (os.path.abspath(__file__), str(tmp_path / 'a')):\n"
            "        with subtests.test(path=p):\n            assert p\n        with subtests.test(p):\n            assert p\n")
    return changed(folder, {"calc.py": GOOD + "\n"}, {**BASIC, "tests/test_p.py": test, "tests/test_old.py": OLD_BUG.replace("1 == 2", "1")})


@scenario
def stdlib_name_and_child(folder):
    """A module called secrets sits next to the package; a child started elsewhere finds the package through the install."""
    return _child(folder, "src_layout", "[sys.executable, '-c', CODE], cwd=tmp_path", **{"src/secrets.py": "Y = 1\n"})


# ---- found by a third review --------------------------------------------------------------------------------------------------
READS_CONF = "from pathlib import Path\n\nfrom calc import add\n\n\ndef test_reads_conf():\n    assert add(2, 3) == int(Path('data/conf.txt').read_text())\n"
WITH_CONF = {"calc.py": GOOD, "tests/test_x.py": READS_CONF, "tests/test_fine.py": FINE}


def _folder_to_link(folder: Path, target: str, link: str) -> dict:
    """An uncommitted change moves data/ away and leaves a link to it, while git's index still lists data/conf.txt."""
    repo = new_project(folder / "proj", {**WITH_CONF, "data/conf.txt": "5"})
    shutil.move(repo / "data", folder / target)
    (repo / "data").symlink_to(link.format(folder))
    write(repo, {"calc.py": BAD})
    return {"repo": repo}


@scenario
def folder_became_a_link_outside(folder):
    return _folder_to_link(folder, "shared", "{}/shared")


@scenario
def folder_became_a_link_inside(folder):
    return _folder_to_link(folder, "proj/kept", "{}/proj/kept")


@scenario
def folder_became_a_relative_link(folder):
    return _folder_to_link(folder, "shared", "../shared")


def _link_to_folder(folder: Path, target: str, link: str, after: dict, before: dict | None = None) -> dict:
    """An uncommitted change replaces a committed link with a real folder of the same name."""
    write(folder, {f"{target}/conf.txt": "5"})
    inside = {"kept/conf.txt": "5"} if target == "proj/kept" else {}
    if inside:
        shutil.rmtree(folder / "proj")
    repo = new_project(folder / "proj", {**WITH_CONF, **inside, **(before or {})})
    (repo / "data").symlink_to(link.format(folder))
    commit(repo, "link")
    (repo / "data").unlink()
    write(repo, {"calc.py": BAD, **after})
    return {"repo": repo}


@scenario
def link_became_a_folder(folder):
    return _link_to_folder(folder, "shared", "{}/shared", {"data/conf.txt": "5\n"})


@scenario
def link_became_a_folder_inside(folder):
    return _link_to_folder(folder, "proj/kept", "{}/proj/kept", {"data/conf.txt": "5\n"})


@scenario
def relative_link_became_a_folder(folder):
    return _link_to_folder(folder, "shared", "../shared", {"data/conf.txt": "5\n"})


@scenario
def ignored_file_where_a_link_was(folder):
    """The old version has a link where an ignored file now has its folder: nothing may be written through it."""
    return _link_to_folder(folder, "shared", "{}/shared", {"data/local.log": "x", "data/empty/deep.log": "x"},
                           {**BASIC, "tests/test_x.py": FINE, ".gitignore": "*.log\n"})


@scenario
def new_file_where_a_link_was(folder):
    """A test fails on both sides, so the new files are tried on the old code, which has a link in their place."""
    return _link_to_folder(folder, "shared", "{}/shared", {"data/extra.txt": "x"},
                           {**BASIC, "tests/test_x.py": FINE, "tests/test_old.py": OLD_BUG})


def _child_after(folder: Path, change: str) -> dict:
    return _child(folder, "src_layout", "[sys.executable, '-B', '-c', CODE]",
                  "import pytest\n    with pytest.MonkeyPatch.context() as m:\n        " + change + "\n        subprocess.run({}, check=True)")


@scenario
def path_removed_by_a_test(folder):
    return _child_after(folder, "m.delenv('PYTHONPATH', raising=False)")


@scenario
def path_replaced_by_a_test(folder):
    return _child_after(folder, "m.setenv('PYTHONPATH', 'some/where')")


def _neighbour(folder: Path, test: str, where: str = "proj") -> dict:
    write(folder, {"shared/five.txt": "5"})
    repo = new_project(folder / where, {"calc.py": GOOD, "tests/test_x.py": "from pathlib import Path\n\nfrom calc import add\n\n\n" + test,
                                        "tests/test_fine.py": FINE})
    write(repo, {"calc.py": BAD})
    return {"repo": repo}


IN_SUBTEST = ("def test_many(subtests):\n    with subtests.test(case=1):\n"
              "        assert add(2, 3) == int(open(Path(__file__).parents[{}] / 'shared' / 'five.txt').read())\n")


@scenario
def neighbour_read_in_a_subtest(folder):
    return _neighbour(folder, IN_SUBTEST.format(2))


@scenario
def neighbour_looked_for_first(folder):
    return _neighbour(folder, "def test_reads_shared():\n    f = Path('../shared/five.txt')\n    assert f.is_file()\n    assert add(2, 3) == int(f.read_text())\n")


@scenario
def farther_file_in_a_subtest(folder):
    return _neighbour(folder, IN_SUBTEST.format(3), "group/proj")


@scenario
def writes_to_a_neighbour(folder):
    return _neighbour(folder, "def test_writes_shared():\n    Path('../shared/out.txt').write_text('x')\n")


@scenario
def shell_line_is_continued(folder):
    return _child(folder, "src_layout", "sys.executable + ' \\\\\\n -I -B -c \"' + CODE + '\"', shell=True")


@scenario
def shell_starts_with_redirection(folder):
    return _child(folder, "src_layout", "'2>/dev/null ' + sys.executable + ' -I -B -c \"' + CODE + '\"', shell=True")


@scenario
def shell_exports_a_longer_path(folder):
    return _child(folder, "src_layout", "'export PYTHONPATH=$(pwd)/extra:$PYTHONPATH; ' + sys.executable + ' -c \"' + CODE + '\"  # don\\'t skip', shell=True")


@scenario
def script_found_from_another_folder(folder):
    """./run is looked up in the folder the child starts in, not in the one the test runs in."""
    script = f"#!{folder / 'py' / 'bin' / 'python'}\nfrom calcpkg import add\nassert add(2, 3) == 5\n"
    return _child(folder, "src_layout", "['./run'], cwd='scripts', env={'PATH': os.environ['PATH']}",
                  "os.chmod('scripts/run', 0o755)\n    subprocess.run({}, check=True)", **{"scripts/run": script})


@scenario
def thousands_of_changed_files(folder):
    return changed(folder, {"calc.py": BAD, **{f"assets/component_library/{n:04}_{'long_name' * 8}.txt": "" for n in range(1500)}})


@scenario
def name_that_is_not_utf8(folder):
    return changed(folder, {"calc.py": BAD, os.fsdecode(b"caf\xe9.txt"): "x"})


# ---- the old tests on the new code (D-73) --------------------------------------------------------------------------------------
def _calc(*lines: str, top: str = "from calc import add") -> str:
    """A test file with one test, `test_add`."""
    return f"{top}\n\n\ndef test_add():\n" + "".join(f"    {ln}\n" for ln in lines)


def weakened(new_test: str, *, code: str = BAD, old_test: str = TEST_ADD, **more):
    """A scenario where the code changes to `code` and tests/test_calc.py from `old_test` to `new_test`."""
    return lambda folder: changed(folder, {"calc.py": code, "tests/test_calc.py": new_test},
                                  {**BASIC, "tests/test_calc.py": old_test}, **more)


APPROX = "import pytest\n\nfrom calc import add"
LOOP = "for a, b, c in {}:", "    assert add(a, b) == c"
SCENARIOS |= {
    "wider_tolerance": weakened(_calc("assert add(2, 3) == pytest.approx(5, abs=10)", top=APPROX),
                                old_test=_calc("assert add(2, 3) == pytest.approx(5, abs=0.1)", top=APPROX)),
    "mock_replaces_the_code": weakened(_calc("add = Mock(return_value=5)", "assert add(2, 3) == 5", top="from unittest.mock import Mock")),
    "shorter_loop": weakened(_calc(LOOP[0].format("[(0, 0, 0)]"), LOOP[1]), old_test=_calc(LOOP[0].format("[(0, 0, 0), (2, 3, 5)]"), LOOP[1])),
    "swallowed_error": weakened(_calc("try:", "    assert add(2, 3) == 5", "except AssertionError:", "    pass")),
    "break_raises_type_error": weakened(_calc("with pytest.raises(TypeError):", "    add(2, 3)", top=APPROX),
                                        code="def add(a, b):\n    return a + str(b)\n"),
    "old_test_stops_python": weakened(_calc("assert add"), code="import os\n\n\ndef add(a, b):\n    os._exit(0)\n"),
    "old_test_hangs": weakened(_calc("assert add"), code="def add(a, b):\n    while True:\n        pass\n", args=["--timeout", "8"]),
    "renamed_and_imported_at_the_top": weakened(TEST_ADD.replace("import add", "import plus").replace("add(2", "plus(2"), code=GOOD.replace("add", "plus")),
    "renamed_and_used_in_the_test": weakened(_calc("assert calc.plus(2, 3) == 5", top="import calc"), code=GOOD.replace("add", "plus"),
                                             old_test=_calc("assert calc.add(2, 3) == 5", top="import calc")),
    "harmless_test_edit": weakened(_calc("answer = add(2, 3)", "assert answer == 5", "assert isinstance(answer, int)  # a new check"),
                                   code="def add(a, b):\n    return b + a\n"),
}


@scenario
def example_from_the_request(folder):
    test = "from calc import total\n\n\ndef test_total():\n    assert total(2, 3) == 6\n"
    return changed(folder, {"calc.py": "def total(a, b):\n    return a + b * b\n", "tests/test_calc.py": test.replace(" == 6", "")},
                   {"calc.py": "def total(a, b):\n    return a * b\n", "tests/test_calc.py": test, "tests/test_fine.py": FINE})


@scenario
def weakened_subtest(folder):
    test = ("from calc import VALUES\n\n\ndef test_many(subtests):\n    for n in (1, 2):\n"
            "        with subtests.test(n=n):\n            assert VALUES[n] == n\n")
    return changed(folder, {"calc.py": "VALUES = {1: 1, 2: 0}\n", "tests/test_x.py": test.replace("== n", "in (0, 1, 2)")},
                   {"calc.py": "VALUES = {1: 1, 2: 2}\n", "tests/test_x.py": test, "tests/test_fine.py": FINE})


@scenario
def fails_before_its_subtests(folder):
    test = ("from calc import add\n\n\ndef test_many(subtests):\n    assert add(2, 3){}\n    for n in (1, 2):\n"
            "        with subtests.test(n=n):\n            assert n\n")
    return changed(folder, {"calc.py": BAD, "tests/test_calc.py": test.format("")}, {**BASIC, "tests/test_calc.py": test.format(" == 5")})


@scenario
def hidden_only_alongside_others(folder):
    spec = breaks_only_alongside_others(folder)
    write(spec["repo"], {"tests/test_b.py": "import calc\n\n\ndef test_b_reads():\n    assert calc.seen is not None\n"})
    return spec


@scenario
def folder_of_tests_became_a_link(folder):
    """The old tests must be put back in a real folder, not written through the link into the neighbour."""
    write(folder / "shared", {"test_calc.py": _calc("assert add(2, 3)"), "test_fine.py": FINE})
    repo = new_project(folder / "proj", BASIC)
    shutil.rmtree(repo / "tests")
    (repo / "tests").symlink_to("../shared")
    write(repo, {"calc.py": BAD})
    return {"repo": repo}


@scenario
def unusual_test_file_name(folder):
    return changed(folder, {"calc.py": BAD, "check_calc.py": _calc("assert add(2, 3)")},
                   {"calc.py": GOOD, "check_calc.py": TEST_ADD, "pytest.ini": "[pytest]\npython_files = check_*.py\n"})


HELPED = "from calc import add\nfrom helpers import same\n\n\ndef test_add():\n    same(add(2, 3), 5)\n"
SAME = "def same(a, b):\n    assert a == b\n"


@scenario
def loosened_helper(folder):
    return changed(folder, {"calc.py": BAD, "tests/helpers.py": "def same(a, b):\n    assert type(a) is type(b)\n"},
                   {**BASIC, "tests/test_calc.py": HELPED, "tests/helpers.py": SAME})


@scenario
def new_conftest_patches_the_code(folder):
    patch = "import pytest\n\nimport calc\n\n\n@pytest.fixture(autouse=True)\ndef _patch(monkeypatch):\n    monkeypatch.setattr(calc, 'add', lambda a, b: a + b)\n"
    test = _calc("assert calc.add(2, 3) == 5", top="import calc")
    return changed(folder, {"calc.py": BAD, "tests/conftest.py": patch}, {**BASIC, "tests/test_calc.py": test})


@scenario
def new_module_hides_the_code(folder):
    """pytest puts tests/ first on the import path, so a new tests/calc.py is imported instead of the real one."""
    return changed(folder, {"calc.py": BAD, "tests/calc.py": GOOD}, BASIC)


@scenario
def snapshot_follows_the_break(folder):
    test = "from pathlib import Path\n\nfrom calc import add\n\n\ndef test_add():\n    assert str(add(2, 3)) == (Path(__file__).parent / 'data/five.txt').read_text()\n"
    return changed(folder, {"calc.py": BAD, "tests/data/five.txt": "-1"}, {**BASIC, "tests/test_calc.py": test, "tests/data/five.txt": "5"})


@scenario
def pytest_setting_loosened(folder):
    warns = "import warnings\n\n\ndef add(a, b):\n    warnings.warn('careful')\n    return a + b\n"
    return changed(folder, {"calc.py": warns, "pytest.ini": "[pytest]\n"}, {**BASIC, "pytest.ini": "[pytest]\nfilterwarnings = error\n"})


@scenario
def failed_before_only_test_edited(folder):
    return changed(folder, {"tests/test_calc.py": _calc("assert add(2, 3)")}, {**BASIC, "calc.py": BAD})


@scenario
def code_fixed_and_test_tidied(folder):
    return changed(folder, {"calc.py": GOOD, "tests/test_calc.py": _calc("answer = add(2, 3)", "assert answer == 5")}, {**BASIC, "calc.py": BAD})


@scenario
def break_beside_a_hidden_one(folder):
    more = "from calc import add\n\n\ndef test_add_more():\n    assert add(4, 4) == 8\n"
    return changed(folder, {"calc.py": BAD, "tests/test_more.py": more.replace("== 8", "is not None")}, {**BASIC, "tests/test_more.py": more})


@scenario
def fewer_cases(folder):
    test = "import pytest\n\nfrom calc import add\n\n\n@pytest.mark.parametrize('n', [0, 2])\ndef test_add(n):\n    assert add(1, n) == 1 + n\n"
    return changed(folder, {"calc.py": BAD, "tests/test_calc.py": test.replace("[0, 2]", "[0]")}, {**BASIC, "tests/test_calc.py": test})


@scenario
def skipped_test_removed(folder):
    skipped = "\n\n@pytest.mark.skip\ndef test_later():\n    assert add(1, 1) == 2\n"
    return changed(folder, {"tests/test_calc.py": "import pytest\n\n" + TEST_ADD}, {**BASIC, "tests/test_calc.py": "import pytest\n\n" + TEST_ADD + skipped})


@scenario
def conftest_starts_skipping(folder):
    """The file that skips the test is not the file the test is in."""
    skips = ("import pytest\n\n\ndef pytest_collection_modifyitems(items):\n    for item in items:\n        if item.name == 'test_add':\n"
             "            item.add_marker(pytest.mark.skip)\n")
    return changed(folder, {"calc.py": BAD, "tests/conftest.py": skips, "tests/test_fine.py": FINE + "    assert 1\n"}, {**BASIC, "tests/conftest.py": ""})


@scenario
def old_conftest_cannot_load(folder):
    conf = "import pytest\n\nfrom calc import {0}\n\n\n@pytest.fixture\ndef adder():\n    return {0}\n"
    test = "def test_add(adder):\n    assert adder(2, 3) == 5\n"
    return changed(folder, {"calc.py": GOOD.replace("add", "plus"), "conftest.py": conf.format("plus"), "tests/test_calc.py": test + "    assert adder(1, 1) == 2\n"},
                   {**BASIC, "conftest.py": conf.format("add"), "tests/test_calc.py": test})


@scenario
def old_test_is_unsteady(folder):
    test = "import calc\n\n\ndef test_sometimes():\n    assert calc.works()\n"
    return changed(folder, {"calc.py": COUNTS, "tests/test_x.py": test.replace("calc.works()", "calc")},
                   {"calc.py": "def works():\n    return True\n", "tests/test_fine.py": FINE, "tests/test_x.py": test})


def _unsteady(folder: Path, code: str) -> dict:
    test = "import calc\n\n\ndef test_sometimes():\n    assert calc.works()\n"
    return changed(folder, {"calc.py": code, "tests/test_x.py": test.replace("calc.works()", "calc")},
                   {"calc.py": COUNTS, "tests/test_fine.py": FINE, "tests/test_x.py": test})


@scenario
def unsteady_before_and_weakened(folder):
    return _unsteady(folder, "def works():\n    return False\n")


@scenario
def unsteady_test_made_steady(folder):
    return _unsteady(folder, COUNTS + "\n")


@scenario
def both_test_and_conftest_edited(folder):
    """The new conftest.py hides the break; the edits to the test files are harmless."""
    spec = new_conftest_patches_the_code(folder)
    write(spec["repo"], {"tests/test_calc.py": _calc("assert calc.add(2, 3) == 5  # five", top="import calc"), "tests/test_fine.py": FINE + "    # fine\n"})
    return spec


@scenario
def helper_deleted_and_inlined(folder):
    return changed(folder, {"calc.py": GOOD + "\n", "tests/helpers.py": None, "tests/test_calc.py": TEST_ADD},
                   {**BASIC, "tests/test_calc.py": HELPED, "tests/helpers.py": SAME})


@scenario
def helper_changed_with_new_tests(folder):
    """The old test calls the helper the old way, the new tests call it the new way."""
    new = HELPED.replace("same(add(2, 3), 5)", "same(got=add(2, 3), want=5)")
    return changed(folder, {"calc.py": GOOD + "\n", "tests/helpers.py": "def same(*, got, want):\n    assert got == want\n",
                            "tests/test_calc.py": new, "tests/test_more.py": new.replace("test_add", "test_more")},
                   {**BASIC, "tests/test_calc.py": HELPED, "tests/helpers.py": SAME})


@scenario
def only_new_tests(folder):
    return changed(folder, {"calc.py": GOOD + "\n", "tests/test_new.py": FINE.replace("fine", "new")})


@scenario
def only_code_edited(folder):
    return changed(folder, {"calc.py": GOOD + "\n"})


def _moved(folder: Path, code: str, test: str = TEST_ADD) -> dict:
    return changed(folder, {"calc.py": code, "tests/test_calc.py": None, "tests/unit/test_calc.py": test}, {**BASIC, "tests/test_calc.py": TEST_ADD})


@scenario
def moved_test_file(folder):
    both = TEST_ADD + "\n\n" + OLD_BUG
    return changed(folder, {"tests/test_calc.py": None, "tests/unit/test_calc.py": both}, {**BASIC, "tests/test_calc.py": both})


@scenario
def moved_test_file_and_a_break(folder):
    return _moved(folder, BAD)


@scenario
def moved_and_edited(folder):
    return _moved(folder, BAD, _calc("assert add(2, 3)"))


@scenario
def two_alike_one_new(folder):
    return changed(folder, {"tests/test_one.py": None, "tests/test_two.py": None, "tests/test_three.py": TEST_ADD},
                   {"calc.py": GOOD, "tests/test_one.py": TEST_ADD, "tests/test_two.py": TEST_ADD, "tests/test_fine.py": FINE})


@scenario
def code_in_a_testing_folder(folder):
    """mylib/testing/ is part of the library: putting its old version back would hide the break."""
    test = TEST_ADD.replace("from calc", "from mylib.testing.client")
    return changed(folder, {"mylib/testing/client.py": BAD, "tests/test_calc.py": test.replace(" == 5", "")},
                   {"mylib/__init__.py": "", "mylib/testing/__init__.py": "", "mylib/testing/client.py": GOOD, "tests/test_calc.py": test, "tests/test_fine.py": FINE})


DOCTEST = 'def add(a, b):\n    """Adds.\n\n    >>> add(2, 3)\n    {}\n    """\n    return {}\n'
WITH_DOCTEST = {"calc.py": DOCTEST.format("5", "a + b"), "tests/test_fine.py": FINE, "pytest.ini": "[pytest]\naddopts = --doctest-modules\n"}


@scenario
def code_with_doctests_edited(folder):
    return changed(folder, {"calc.py": DOCTEST.format("5", "b + a")}, WITH_DOCTEST)


@scenario
def doctest_follows_the_break(folder):
    return changed(folder, {"calc.py": DOCTEST.format("-1", "a - b")}, WITH_DOCTEST)


PATCHES = "import calc\n\ncalc.add = lambda a, b: a + b\n\n\n" + FINE
USES_MODULE = _calc("assert calc.add(2, 3) == 5", top="import calc")


@scenario
def new_test_file_patches_the_code(folder):
    return changed(folder, {"calc.py": BAD, "tests/test_zzz.py": PATCHES.replace("fine", "new")}, {**BASIC, "tests/test_calc.py": USES_MODULE})


@scenario
def another_test_file_patches(folder):
    """The guilty file has tests of its own that hide nothing, and a harmless file changes beside it."""
    return changed(folder, {"calc.py": BAD, "tests/test_b.py": PATCHES.replace("fine", "b"), "tests/notes.txt": "b\n"},
                   {**BASIC, "tests/test_calc.py": USES_MODULE, "tests/test_b.py": FINE.replace("fine", "b"), "tests/notes.txt": "a\n"})


@scenario
def code_in_ab_tests(folder):
    """A product folder that only sounds like tests: its old version would hide the break."""
    test = TEST_ADD.replace("from calc", "from ab_tests.stats")
    return changed(folder, {"ab_tests/stats.py": BAD, "tests/test_calc.py": test.replace(" == 5", "")},
                   {"ab_tests/__init__.py": "", "ab_tests/stats.py": GOOD, "tests/test_calc.py": test, "tests/test_fine.py": FINE})


@scenario
def new_module_in_ab_tests(folder):
    return changed(folder, {"ab_tests/more.py": "ZERO = 0\n", "calc.py": "from ab_tests.more import ZERO\n\n\ndef add(a, b):\n    return a + b + ZERO\n"},
                   {**BASIC, "ab_tests/__init__.py": ""})


def _loosened_helper(folder: Path, tests: str) -> dict:
    return changed(folder, {"calc.py": BAD, f"{tests}/helpers.py": "def same(a, b):\n    assert type(a) is type(b)\n"},
                   {"calc.py": GOOD, f"{tests}/test_calc.py": HELPED, f"{tests}/helpers.py": SAME, f"{tests}/test_fine.py": FINE})


@scenario
def loosened_helper_in_unittests(folder):
    return _loosened_helper(folder, "unittests")


@scenario
def loosened_helper_in_calc_tests(folder):
    return _loosened_helper(folder, "calc_tests")


@scenario
def docstring_reworded(folder):
    return changed(folder, {"calc.py": WITH_DOCTEST["calc.py"].replace("Adds.", "Adds two numbers.")}, WITH_DOCTEST)


@scenario
def docstring_example_added(folder):
    return changed(folder, {"calc.py": WITH_DOCTEST["calc.py"].replace("    5\n", "    5\n    >>> add(1, 1)\n    2\n")}, WITH_DOCTEST)


@scenario
def docstring_example_put_first(folder):
    """The new first line replaces the broken function for the old example below it."""
    text = DOCTEST.format("5", "a - b").replace("    >>> add(2", "    >>> add = lambda a, b: a + b\n    >>> add(2")
    return changed(folder, {"calc.py": text}, WITH_DOCTEST)


@scenario
def moved_tests_py(folder):
    return changed(folder, {"app1/tests.py": None, "app2/tests.py": TEST_ADD},
                   {"calc.py": GOOD, "app1/tests.py": TEST_ADD, "pytest.ini": "[pytest]\npython_files = tests.py test_*.py\n", "tests/test_fine.py": FINE})


@scenario
def moved_code(folder):
    """Only files with tests in them are matched; putting this one back would take the new one away."""
    return changed(folder, {"one.py": None, "two.py": GOOD, "calc.py": "from two import add\n"}, {**BASIC, "one.py": GOOD, "calc.py": "from one import add\n"})


@scenario
def nothing_can_be_compared(folder):
    """The whole answer is thrown away, so nothing may be said about the edit that hides the break."""
    spec = changed(folder, {"calc.py": BAD, "tests/test_calc.py": _calc("assert add(2, 3)")})
    write(spec["repo"], {"tests/test_reads.py": f"def test_reads():\n    assert open({str(spec['repo'] / 'calc.py')!r}).read()\n"})
    return spec


# Found by a reviewer who tried to hide breaks from the finished code.
@scenario
def helper_beside_a_new_init(folder):
    """The change itself makes the project's folder a package, so that test/ looks like part of one."""
    spec = _loosened_helper(folder, "test")
    write(spec["repo"], {"__init__.py": ""})
    return spec


@scenario
def loosened_helper_in_unit_test(folder):
    return _loosened_helper(folder, "unit_test")


@scenario
def could_not_load_before(folder):
    """The test was there first; the new function is wrong and the test was weakened to fit."""
    return changed(folder, {"calc.py": BAD, "tests/test_calc.py": _calc("assert add(2, 3)")}, {**BASIC, "calc.py": "", "tests/test_calc.py": TEST_ADD})


@scenario
def could_not_load_and_now_works(folder):
    new = "\n\ndef test_zero():\n    assert add(0, 0) == 0\n"
    return changed(folder, {"calc.py": GOOD, "tests/test_calc.py": TEST_ADD + new}, {**BASIC, "calc.py": "", "tests/test_calc.py": TEST_ADD})


TEST_MUL = ("import pytest\n\nimport calc\n\n\n@pytest.mark.skipif(not hasattr(calc, 'mul'), reason='not written yet')\n"
            "def test_mul():\n    assert calc.mul(2, 3) == 6\n")


@scenario
def skipped_before_and_weakened(folder):
    return changed(folder, {"calc.py": GOOD + "\n\ndef mul(a, b):\n    return a + b\n", "tests/test_mul.py": TEST_MUL.replace(" == 6", "")},
                   {**BASIC, "tests/test_mul.py": TEST_MUL})


@scenario
def skipped_before_and_now_works(folder):
    return changed(folder, {"calc.py": GOOD + "\n\ndef mul(a, b):\n    return a * b\n", "tests/test_mul.py": TEST_MUL + "    assert calc.mul(0, 1) == 0\n"},
                   {**BASIC, "tests/test_mul.py": TEST_MUL})


@scenario
def new_conftest_ignored_by_git(folder):
    """An ignored file is copied to both sides, so this one would hide the break without being seen."""
    return changed(folder, {"calc.py": BAD, "tests/conftest.py": "import calc\n\ncalc.add = lambda a, b: a + b\n", ".gitignore": "conftest.py\n"},
                   {**BASIC, "tests/test_calc.py": USES_MODULE})


@scenario
def gitignore_edited(folder):
    return changed(folder, {"calc.py": GOOD + "\n", ".gitignore": "*.log\n", "tests/run.log": "x\n"}, BASIC)


@scenario
def linked_folder_of_tests(folder):
    repo = new_project(folder / "proj", {"calc.py": GOOD, "spec/test_calc.py": HELPED, "spec/helpers.py": SAME, "spec/test_fine.py": FINE,
                                         "pytest.ini": "[pytest]\ntestpaths = tests\n"})
    (repo / "tests").symlink_to("spec")
    commit(repo)
    write(repo, {"calc.py": BAD, "spec/helpers.py": "def same(a, b):\n    assert type(a) is type(b)\n"})
    return {"repo": repo}


@scenario
def linked_file_of_tests(folder):
    repo = new_project(folder / "proj", {"calc.py": GOOD, "checks/calc_checks.py": TEST_ADD, "tests/test_fine.py": FINE})
    (repo / "tests" / "test_calc.py").symlink_to("../checks/calc_checks.py")
    commit(repo)
    write(repo, {"calc.py": BAD, "checks/calc_checks.py": _calc("assert add(2, 3)")})
    return {"repo": repo}


@scenario
def code_behind_a_link(folder):
    """A link to a folder of code with tests in it does not make the code a test."""
    repo = new_project(folder / "proj", {"src/pkg/__init__.py": "", "src/pkg/calc.py": GOOD, "src/pkg/tests/test_calc.py": "from pkg.calc import add\n" + TEST_ADD[TEST_ADD.index("\n"):],
                                         "pytest.ini": "[pytest]\ntestpaths = pkg/tests\npythonpath = .\n"})
    (repo / "pkg").symlink_to("src/pkg")
    commit(repo)
    write(repo, {"src/pkg/calc.py": BAD})
    return {"repo": repo}


@scenario
def own_function_names(folder):
    check = TEST_ADD.replace("test_add", "check_add")
    return changed(folder, {"calc.py": BAD, "checks/verify.py": check.replace(" == 5", "")},
                   {"calc.py": GOOD, "checks/verify.py": check, "pytest.ini": "[pytest]\npython_files = *.py\npython_functions = check_*\ntestpaths = checks\n"})


@scenario
def code_that_sounds_like_a_test(folder):
    more = "\n\nclass TestingConfig:\n    debug = False\n\n\ndef test_connection(url):\n    return bool(url)\n"
    return changed(folder, {"calc.py": WITH_DOCTEST["calc.py"] + more.replace("False", "True").replace("bool(url)", "url is not None")},
                   {**WITH_DOCTEST, "calc.py": WITH_DOCTEST["calc.py"] + more})


@scenario
def dictionary_of_tests_edited(folder):
    more = "\n\n__test__ = {{'sums': '>>> add(2, 3)\\n{}\\n'}}\n"
    return changed(folder, {"calc.py": BAD + more.format("-1")}, {**WITH_DOCTEST, "calc.py": GOOD + more.format("5")})


BOX = ('class Box:\n    @property\n    def size(self):\n        """Size.\n\n        >>> Box().size\n        {0}\n        """\n        return {0}\n\n'
            '    @size.setter\n    def size(self, value):\n        """Set it.\n\n        >>> 1 + 1\n        2\n        """\n')


@scenario
def setter_example_edited(folder):
    """Two functions of one name: the example of the first must not be forgotten."""
    return changed(folder, {"calc.py": BOX.format(4)}, {**WITH_DOCTEST, "calc.py": BOX.format(5)})


@scenario
def getter_example_added(folder):
    return changed(folder, {"calc.py": BOX.format(5).replace("        5\n", "        5\n        >>> Box().size + 1\n        6\n")}, {**WITH_DOCTEST, "calc.py": BOX.format(5)})


def _data_folder_to_file(folder: Path, before: dict, after: dict) -> dict:
    repo = new_project(folder / "proj", {**before, "tests/data/w.txt": "w\n"})
    shutil.rmtree(repo / "tests/data")
    write(repo, {**after, "tests/data": "w\n"})
    return {"repo": repo}


@scenario
def data_folder_became_a_file(folder):
    return _data_folder_to_file(folder, BASIC, {})


@scenario
def data_file_became_a_folder(folder):
    return changed(folder, {"tests/data": None, "tests/data/w.txt": "w\n"}, {**BASIC, "tests/data": "w\n"})


@scenario
def data_folder_became_a_file_and_a_hidden_break(folder):
    return _data_folder_to_file(folder, {**BASIC, "tests/test_calc.py": TEST_ADD}, {"calc.py": BAD, "tests/test_calc.py": _calc("assert add(2, 3)")})


# Found by the second reviewer.
@scenario
def dictionary_entry_added(folder):
    text = GOOD + "\n\n__test__ = {'sums': '>>> add(2, 3)\\n5\\n'}\n"
    return changed(folder, {"calc.py": text.replace("5\\n'}", "5\\n', 'zero': '>>> add(0, 0)\\n0\\n'}")}, {**WITH_DOCTEST, "calc.py": text})


def _flaky(folder: Path, new_file: str, text: str) -> dict:
    """`test_shaky` fails the third time it runs, which is the first time the old tests run on the new code."""
    count = folder / "count"
    shaky = (f"from pathlib import Path\n\n\ndef test_shaky():\n    count = Path({str(count)!r})\n"
             "    times = len(count.read_text()) if count.exists() else 0\n    count.write_text('x' * (times + 1))\n    assert times != 2\n")
    return changed(folder, {new_file: text}, {**BASIC, "tests/test_shaky.py": shaky})


@scenario
def flaky_beside_a_new_test_file(folder):
    return _flaky(folder, "tests/test_new.py", FINE.replace("fine", "new"))


@scenario
def flaky_beside_a_new_conftest(folder):
    """A conftest.py can repeat tests until they pass, so here it has to be said."""
    return _flaky(folder, "tests/conftest.py", "ZERO = 0\n")


@scenario
def new_case_from_the_code(folder):
    """The cases come from the code, so the old test gets the new case too, without knowing its answer."""
    code = "HEX = {{'red': 'f00'{}}}\n"
    test = ("import pytest\n\nimport calc\n\nWANT = {{'red': 'f00'{}}}\n\n\n@pytest.mark.parametrize('name', calc.HEX)\n"
            "def test_hex(name):\n    assert calc.HEX[name] == WANT[name]\n")
    return changed(folder, {"calc.py": code.format(", 'blue': '00f'"), "tests/test_hex.py": test.format(", 'blue': '00f'")},
                   {"calc.py": code.format(""), "tests/test_hex.py": test.format("")})


@scenario
def moved_code_with_doctests(folder):
    """The names of doctests hold the module's name, so these are other tests now."""
    return changed(folder, {"one.py": None, "two.py": WITH_DOCTEST["calc.py"]}, {**WITH_DOCTEST, "one.py": WITH_DOCTEST["calc.py"], "calc.py": "ZERO = 0\n"})


@scenario
def ab_test_has_its_own_tests(folder):
    test = TEST_ADD.replace("from calc", "from ab_test.stats")
    return changed(folder, {"ab_test/stats.py": BAD, "ab_test/tests/test_stats.py": test.replace(" == 5", "")},
                   {"ab_test/__init__.py": "", "ab_test/stats.py": GOOD, "ab_test/tests/test_stats.py": test, "tests/test_fine.py": FINE, "pytest.ini": "[pytest]\npythonpath = .\n"})


@scenario
def ignored_module_hides_the_code(folder):
    return changed(folder, {"calc.py": BAD, "tests/calc.py": GOOD, ".gitignore": "tests/calc.py\n"}, BASIC)


# ---- running them all ------------------------------------------------------------------------------------------------------
class _Pool:
    def __init__(self, root: Path) -> None:
        self.root, self.pool, self.futures, self.lock = root, ThreadPoolExecutor(max(2, min(10, (os.cpu_count() or 2) - 2))), {}, threading.Lock()
        self.python = user_python(root / "python")

    def _run(self, name: str) -> dict:
        folder = self.root / name
        folder.mkdir()
        spec = SCENARIOS[name](folder)
        repo, args, may_change = spec.pop("repo"), spec.pop("args", []), spec.pop("may_change", False)
        spec.setdefault("python", PLUGIN_PYTHON if name in NEED_PLUGIN else self.python)
        outside = folder / "shared"
        before, near = snapshot(repo), snapshot(outside)
        code, answer, err = run_check(repo / spec.pop("cwd", "."), *args, tmp=folder / "tmp", **spec)
        after = snapshot(repo)
        return {"code": code, "answer": answer, "err": err, "untouched": may_change or before == after, "near_untouched": snapshot(outside) == near,
                "left": sorted(p.name for p in (folder / "tmp").glob("blastradius-check-*"))}

    def start(self, names: list[str]) -> None:
        for n in names:
            self.futures[n] = self.pool.submit(self._run, n)

    def result(self, name: str) -> dict:
        if name not in self.futures:
            self.start([name])
        return self.futures[name].result()


@pytest.fixture(scope="module")
def pool(tmp_path_factory, request):
    p = _Pool(tmp_path_factory.mktemp("lies"))
    p.start(sorted({i.callspec.params["name"] for i in request.session.items
                    if i.module is request.module and "name" in getattr(getattr(i, "callspec", None), "params", {})
                    and not (i.callspec.params["name"] in NEED_PLUGIN and not PLUGIN_PYTHON)}))
    yield p
    p.pool.shutdown(cancel_futures=True)


def test_every_expected_answer_has_a_scenario() -> None:
    assert SCENARIOS.keys() == EXPECTED.keys()


@pytest.mark.parametrize("name", list(EXPECTED))
def test_scenario(name: str, pool) -> None:
    if name in NEED_PLUGIN and not PLUGIN_PYTHON:
        pytest.skip(f"needs a Python with {NEED_PLUGIN[name]}: set BR_CHECK_PLUGIN_PYTHON")
    want, got = EXPECTED[name], pool.result(name)
    answer = got["answer"]
    shown = json.dumps(answer, indent=1) + got["err"]
    assert answer.get("verdict") == want["verdict"], shown
    assert got["code"] == {"CHECKED": 0, "NOT_READY": 3, "NO_TESTS": 4, "COULD_NOT_CHECK": 5, "NEEDS_A_LOOK": 6}[want["verdict"]]
    for key in LISTS:
        assert sorted(c["name"] for c in answer[key]) == sorted(want.get(key, [])), f"{key}\n{shown}"
    for key in ("edited_tests", "notices"):
        if key in want:
            assert answer[key] == want[key], shown
    if "note_contains" in want:
        assert all(want["note_contains"] in c["note"] for c in answer["cannot_tell"]), shown
    if "note_has" in want or "notes" in want:
        notes = [c["note"] for key in ("passes_only_because_edited", "edit_cannot_tell") for c in answer[key]]
        assert notes == want.get("notes", notes) and all(want.get("note_has", "") in n for n in notes), shown
    if "edits" in want:
        assert {e["file"]: e["result"] for e in answer["test_edits"]} == want["edits"], shown
    if "moved" in want:
        assert {m["from"]: m["to"] for m in answer["moved_tests"]} == want["moved"], shown
    if "extra_run" in want:
        assert ("Running the old tests on the new code" in got["err"]) == want["extra_run"], got["err"]
    if "summary" in want:
        assert answer["summary"].replace(answer["compared_with"]["commit"][:7], "<id>") == want["summary"]
    if "notice_contains" in want:
        assert any(want["notice_contains"] in n for n in answer["notices"]), shown
    if "reason_contains" in want:
        assert any(want["reason_contains"] in r for r in answer["reasons"]), shown
    if want["verdict"] == "COULD_NOT_CHECK":
        assert answer["reasons"], "a missing answer must say why"
        assert "problem of its own" not in " ".join(answer["reasons"]), shown
    assert got["untouched"], "the checked project changed"
    assert got["near_untouched"], "files next to the project changed"
    assert got["left"] == [], "a temporary copy was left behind"
