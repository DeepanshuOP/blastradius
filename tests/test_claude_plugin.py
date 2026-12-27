"""The Claude Code plugin (D-74), as it is installed: the built folder, started the way Claude Code starts it.

No mocks: real git projects, real pytest, and the JSON that Claude Code 2.1.358 sends to a hook.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from tests.check_projects import commit, example, git, new_project, user_python, write

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_claude_plugin import build  # noqa: E402

GOOD, BAD = "def add(a, b):\n    return a + b\n", "def add(a, b):\n    return a - b\n"
TEST = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
WEAK = TEST.replace(" == 5", "")
CALC = {"calc.py": GOOD, "tests/test_calc.py": TEST, "README.md": "# Calc\n"}


class Claude:
    """One Claude Code session, as far as the plugin can see it."""

    def __init__(self, plugin: Path, project: Path, data: Path, python: Path | None, session: str = "3f0c-1") -> None:
        self.plugin, self.project, self.data, self.session, self.message = plugin, project, data, session, "m1"
        self.cwd = project
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "GIT_", "PYTEST")) and k != "VIRTUAL_ENV"}
        if python:
            self.env["VIRTUAL_ENV"] = str(python.parent.parent)
        self.hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]

    def run(self, args: list[str], stdin: str = "") -> subprocess.CompletedProcess:
        env = self.env | {"CLAUDE_PLUGIN_ROOT": str(self.plugin), "CLAUDE_PLUGIN_DATA": str(self.data), "CLAUDE_CODE_SESSION_ID": self.session}
        return subprocess.run(args, input=stdin, capture_output=True, text=True, cwd=self.cwd, env=env, timeout=170)

    def hook(self, name: str, **more) -> dict:
        event = {"session_id": self.session, "prompt_id": self.message, "cwd": str(self.cwd), "hook_event_name": name,
                 "permission_mode": "acceptEdits", "background_tasks": [], **more}
        hook = self.hooks[name][0]["hooks"][0]
        p = self.run([hook["command"], *(a.replace("${CLAUDE_PLUGIN_ROOT}", str(self.plugin)) for a in hook["args"])], json.dumps(event))
        assert p.returncode == 0, p.stderr
        self.progress = p.stderr
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def start(self) -> "Claude":
        assert self.hook("SessionStart", source="startup") == {}
        return self

    def stop(self, **more) -> dict:
        return self.hook("Stop", stop_hook_active=False, **more)

    def check(self, *options: str) -> str:
        p = self.run(["sh", str(self.plugin / "scripts" / "run.sh"), "check", str(self.data), *options])
        assert p.returncode == 0, p.stderr
        return p.stdout


def blocked(result: dict) -> bool:
    return result.get("decision") == "block"


def said(result: dict) -> str:
    assert result.keys() <= {"systemMessage"}, result
    return result.get("systemMessage", "")


@pytest.fixture(scope="module")
def plugin(tmp_path_factory) -> Path:
    return build(tmp_path_factory.mktemp("built") / "plugin")


@pytest.fixture(scope="module")
def python(tmp_path_factory) -> Path:
    return user_python(tmp_path_factory.mktemp("py") / "env")


@pytest.fixture
def claude(plugin, python, tmp_path) -> Claude:
    return Claude(plugin, new_project(tmp_path / "calc", CALC), tmp_path / "data", python)


def patched(plugin: Path, folder: Path, old: str, new: str) -> Path:
    """A copy of the built plugin with one line of plugin.py changed."""
    copy = shutil.copytree(plugin, folder)
    text = (copy / "scripts" / "plugin.py").read_text()
    assert text.count(old) == 1
    (copy / "scripts" / "plugin.py").write_text(text.replace(old, new))
    return copy


# ---- the main road --------------------------------------------------------------------------------------------------
def test_a_break_sends_claude_back_and_a_fix_lets_it_finish(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD})
    first = claude.stop()
    assert blocked(first)
    assert "tests/test_calc.py::test_add: worked before, fails now: assert -1 == 5" in first["reason"]
    assert "failing test first" in first["reason"]
    write(claude.project, {"calc.py": GOOD + "\n\ndef double(a):\n    return add(a, a)\n"})
    assert said(claude.stop()) == "BlastRadius: CHECKED. Nothing that worked when this session started is broken."


def test_a_break_that_was_committed_is_still_found(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD})
    commit(claude.project, "all good, honest")
    assert blocked(claude.stop())


def test_undoing_the_change_is_a_fix(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD})
    assert blocked(claude.stop())
    git(claude.project, "checkout", "--quiet", "--", "calc.py")
    assert "back to how it was" in said(claude.stop())
    assert claude.stop() == {}


# ---- never a loop ---------------------------------------------------------------------------------------------------
def test_the_same_code_never_sends_claude_back_twice(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD})
    assert blocked(claude.stop())
    assert said(claude.stop()).startswith("BlastRadius: NOT READY. Failing now, and not when this session started: test_add.")
    assert claude.stop() == {}


def test_changing_code_sends_claude_back_three_times_at_most(claude) -> None:
    claude.start()
    results = []
    for n in range(5):
        write(claude.project, {"calc.py": BAD + "#" * n + "\n"})
        results.append(claude.stop())
    assert [blocked(r) for r in results] == [True, True, True, False, False]
    assert all("NOT READY. Failing now, and not when this session started: test_add." in said(r) for r in results[3:])
    claude.message = "m2"                                        # the person says something: Claude may be sent back again
    write(claude.project, {"calc.py": BAD + "# again\n"})
    assert blocked(claude.stop())


def test_without_a_message_id_the_limit_holds_for_the_session(claude) -> None:
    claude.start()
    claude.message = None
    results = []
    for n in range(5):
        write(claude.project, {"calc.py": BAD + "#" * n + "\n"})
        results.append(blocked(claude.stop()))
    assert results == [True, True, True, False, False]


def test_what_cannot_be_counted_never_blocks(claude) -> None:
    claude.data.write_text("a file where the folder should be")
    claude.hook("SessionStart", source="startup")
    write(claude.project, {"calc.py": BAD})
    assert "NOT READY" in said(claude.stop())


def test_what_claude_explained_is_not_asked_again_but_the_person_hears_it(claude) -> None:
    """A test that is meant to fail: Claude says so once, and later changes don't start it all over."""
    claude.start()
    write(claude.project, {"tests/test_new.py": "def test_not_built_yet():\n    assert False\n"})
    assert blocked(claude.stop())
    assert "test_not_built_yet" in said(claude.stop())
    claude.message = "m2"
    write(claude.project, {"calc.py": GOOD + "\n"})
    assert "NOT READY. Failing now, and not when this session started: test_not_built_yet." in said(claude.stop())
    write(claude.project, {"calc.py": BAD})                      # something new is another matter
    assert blocked(claude.stop())


def test_a_bug_in_the_plugin_never_blocks_and_never_looks_like_an_answer(claude, plugin, tmp_path) -> None:
    claude.start()
    claude.plugin = patched(plugin, tmp_path / "broken",
                            '    folder = where(Path(notes.folder), Path(event["cwd"]))\n', "    raise KeyError('oops')\n")
    write(claude.project, {"calc.py": BAD})
    assert "COULD NOT CHECK, so something may be broken. The plugin ran into a problem of its own: KeyError" in said(claude.stop())


# ---- the person hears it --------------------------------------------------------------------------------------------
def test_needs_a_look_is_explained_by_claude_and_then_told_by_the_plugin(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD, "tests/test_calc.py": WEAK})
    asked = claude.stop()
    assert asked.keys() == {"hookSpecificOutput"}
    text = asked["hookSpecificOutput"]["additionalContext"]
    assert "the old version fails on your new code: assert -1 == 5" in text and "what each of these tests checked before" in text
    assert said(claude.stop()).startswith("BlastRadius: NEEDS A LOOK. test_add: passes only because the test was changed.")
    write(claude.project, {"calc.py": BAD + "\n"})               # one follow-up, not one per change
    assert "NEEDS A LOOK" in said(claude.stop())


def test_could_not_check_is_told_once_per_reason_and_claude_is_not_sent_back(claude, tmp_path) -> None:
    venv.create(tmp_path / "empty", with_pip=False, symlinks=True)
    claude.env["VIRTUAL_ENV"] = str(tmp_path / "empty")
    claude.start()
    write(claude.project, {"calc.py": BAD})
    first = said(claude.stop())
    assert first.startswith("BlastRadius: COULD NOT CHECK, so something may be broken. pytest is not installed")
    assert "/blastradius:check --python" in first
    write(claude.project, {"calc.py": BAD + "\n"})
    assert claude.stop() == {}


def test_an_unclear_answer_names_the_test(claude) -> None:
    claude.start()
    flips = ("import tempfile\nfrom pathlib import Path\n\n\ndef test_coin():\n    seen = Path(tempfile.gettempdir()) / 'coin'\n"
             "    count = int(seen.read_text()) if seen.exists() else 0\n    seen.write_text(str(count + 1))\n    assert count % 2\n")
    claude.env["TMPDIR"] = str(claude.data.parent)
    write(claude.project, {"tests/test_coin.py": flips})
    assert said(claude.stop()).endswith("It is about test_coin.")


def test_silence_never_follows_a_break(claude, tmp_path, python) -> None:
    """The reason was told before, but since then Claude was sent back: finishing without a word would look like a fix."""
    venv.create(tmp_path / "empty", with_pip=False, symlinks=True)
    claude.start()
    results = []
    for n, env in enumerate([tmp_path / "empty", python.parent.parent, tmp_path / "empty"]):
        claude.env["VIRTUAL_ENV"] = str(env)
        write(claude.project, {"calc.py": BAD + "#" * n + "\n"})
        results.append(claude.stop())
    assert "COULD NOT CHECK" in said(results[0]) and blocked(results[1]) and "COULD NOT CHECK" in said(results[2])


def test_no_tests_is_told_once(plugin, python, tmp_path) -> None:
    claude = Claude(plugin, new_project(tmp_path / "calc", {"calc.py": GOOD}), tmp_path / "data", python).start()
    write(claude.project, {"calc.py": BAD})
    assert "NO TESTS ran" in said(claude.stop())
    write(claude.project, {"calc.py": BAD + "\n"})
    assert claude.stop() == {}


# ---- out of the way -------------------------------------------------------------------------------------------------
def test_no_check_when_no_code_changed(claude) -> None:
    write(claude.project, {"calc.py": GOOD + "# an edit from before the session\n"})
    claude.start()
    assert claude.stop() == {}
    write(claude.project, {"README.md": "# Calc, now with more words\n", "docs/guide.rst": "Guide\n"})
    assert claude.stop() == {}


def test_no_check_in_plan_mode_or_while_a_helper_works(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD})
    assert claude.stop(permission_mode="plan") == {}
    assert claude.stop(background_tasks=[{"id": "1", "type": "subagent", "status": "running", "description": "x"}]) == {}
    assert blocked(claude.stop(background_tasks=[{"id": "2", "type": "shell", "status": "running", "description": "dev server"}]))


# ---- projects whose tests need more time than there is (D-75) ---------------------------------------------------------------
def slow_project(claude, plugin, folder: Path, wait: int, files: int, seconds: float) -> None:
    """The example project with more test files that have nothing to do with it, and a plugin that waits less long."""
    write(claude.project, {f"tests/test_other_{n:02}.py": f"import time\n\n\ndef test_other_{n}():\n    time.sleep({seconds})\n" for n in range(files)})
    commit(claude.project)
    claude.plugin = patched(plugin, folder, "WAIT = 120 ", f"WAIT = {wait} ")


def notes(claude) -> dict:
    return json.loads((claude.data / "sessions" / f"{claude.session}.json").read_text())


def known_slow(claude) -> None:
    """As after a check in this session that did not finish."""
    claude.start()
    (claude.data / "sessions" / f"{claude.session}.json").write_text(json.dumps(notes(claude) | {"slow": True}))


def test_a_slow_project_gets_its_related_tests_and_is_remembered(claude, plugin, tmp_path) -> None:
    slow_project(claude, plugin, tmp_path / "hurried", 75, 30, 3)
    claude.start()
    write(claude.project, {"calc.py": BAD})
    first = claude.stop()
    assert "Running all tests" in claude.progress
    assert blocked(first) and "tests/test_calc.py::test_add: worked before, fails now" in first["reason"] and "of 31 test files" in first["reason"]
    again = said(claude.stop())
    assert again.startswith("BlastRadius: NOT READY. Failing now, and not when this session started: test_add. Only ") and again.endswith(" of 31 test files, so there may be more.")
    git(claude.project, "checkout", "--quiet", "--", "calc.py")
    claude.session = "another-one"
    claude.start()
    write(claude.project, {"calc.py": BAD})
    assert blocked(claude.stop())
    assert "Running all tests" not in claude.progress
    mark = next((claude.data / "slow").iterdir())
    os.utime(mark, (0, mark.stat().st_mtime - 8 * 86400))        # more than a week later the project has become fast
    for n in range(30):
        (claude.project / f"tests/test_other_{n:02}.py").write_text("def test_quick():\n    pass\n")
    git(claude.project, "checkout", "--quiet", "--", "calc.py")
    commit(claude.project)
    claude.session = "a-third-one"
    claude.start()
    write(claude.project, {"calc.py": GOOD + "\n"})
    assert "CHECKED. Nothing that worked" in said(claude.stop())
    assert "Running all tests" in claude.progress and not mark.exists()


def test_a_part_is_explained_once_and_then_told_in_one_line(claude, plugin, tmp_path) -> None:
    slow_project(claude, plugin, tmp_path / "same", 120, 8, 0)
    known_slow(claude)
    write(claude.project, {"calc.py": GOOD + "\n"})
    assert said(claude.stop()) == (
        "BlastRadius: COULD NOT CHECK everything, so something may still be broken. This project's tests need more than the 2 minutes an automatic check "
        "waits, so it runs the ones most related to the change. Only 1 test was run, from 1 of 9 test files. Nothing that worked when this session started is broken in those. "
        "To try checking everything, type /blastradius:check")
    for n in range(2, 4):
        write(claude.project, {"calc.py": GOOD + "\n" * n})
        assert said(claude.stop()) == ("BlastRadius: COULD NOT CHECK everything. Only 1 test was run, from 1 of 9 test files. "
                                       "Nothing that worked when this session started is broken in those.")


def test_what_was_broken_runs_first_until_it_works(claude, plugin, tmp_path) -> None:
    """A break in a test that nothing links to the change: after the fix, exactly that test has to run again."""
    write(claude.project, {"app.py": "import calc\n\n\ndef start():\n    return calc.add(2, 3)\n", "tests/test_calc.py": "def test_nothing():\n    pass\n",
                           "tests/test_zzz.py": "import app\n\n\ndef test_through_app():\n    assert app.start() == 5\n"})
    slow_project(claude, plugin, tmp_path / "same", 120, 8, 0)
    known_slow(claude)
    file = claude.data / "sessions" / f"{claude.session}.json"
    file.write_text(json.dumps(notes(claude) | {"broken": ["tests/test_zzz.py"]}))
    write(claude.project, {"calc.py": BAD})
    assert blocked(claude.stop())
    write(claude.project, {"calc.py": BAD + "\n"})
    assert "test_through_app" in claude.stop().get("reason", "")
    write(claude.project, {"calc.py": GOOD + "\n"})
    assert "COULD NOT CHECK everything" in said(claude.stop())
    assert notes(claude)["broken"] == []


def test_when_not_even_one_test_fits_it_stops_trying(claude, plugin, tmp_path) -> None:
    write(claude.project, {"tests/test_calc.py": TEST.replace("    assert", "    import time\n    time.sleep(100)\n    assert")})
    slow_project(claude, plugin, tmp_path / "hurried", 6, 1, 100)
    claude.env["TMPDIR"] = str(tmp_path / "tmp")
    (tmp_path / "tmp").mkdir()
    claude.start()
    results = []
    for n in range(3):
        write(claude.project, {"calc.py": BAD + "#" * n + "\n"})
        results.append(claude.stop())
    assert "To check anyway, type /blastradius:check" in said(results[0])
    assert results[1:] == [{}, {}] and "Running" not in claude.progress
    assert list((tmp_path / "tmp").iterdir()) == []


def test_nothing_reads_what_the_person_writes(claude) -> None:
    assert claude.hooks.keys() == {"SessionStart", "Stop"}


def test_added_in_the_middle_of_a_session(claude) -> None:
    """No start was saved. What Claude committed before is not compared, so that has to be said, once."""
    write(claude.project, {"calc.py": BAD, "tests/test_fine.py": "def test_fine():\n    pass\n"})
    short = commit(claude.project)[:7]
    late = (f"BlastRadius was added after this session started, so it compares with your last commit, {short}. "
            "Anything committed earlier in this session isn't included.")
    assert said(claude.stop()) == f"BlastRadius: {late}"
    write(claude.project, {"calc.py": BAD + "\n"})
    assert said(claude.stop()) == f"BlastRadius: CHECKED. Nothing that worked at commit {short} is broken. 1 test was already failing then and still fails."


def test_added_in_the_middle_with_changes_that_are_not_committed(claude) -> None:
    write(claude.project, {"calc.py": BAD})
    first = claude.stop()
    assert blocked(first) and "start of this session" not in first["reason"]
    text = said(claude.stop())
    assert "Failing now, and not at commit " in text and "BlastRadius was added after this session started" in text
    write(claude.project, {"calc.py": GOOD + "\n"})
    assert "was added" not in said(claude.stop())


def test_a_check_stopped_from_outside_is_made_up_for(claude) -> None:
    """Esc: Claude Code ends the hook. Nothing is saved, so the next stop checks."""
    write(claude.project, {"tests/test_slow.py": "import time\n\n\ndef test_slow():\n    time.sleep(3)\n"})
    commit(claude.project)
    claude.start()
    notes = next(claude.data.glob("sessions/*.json"))
    before = notes.read_text()
    write(claude.project, {"calc.py": BAD})
    env = claude.env | {"CLAUDE_PLUGIN_DATA": str(claude.data), "CLAUDE_CODE_SESSION_ID": claude.session}
    p = subprocess.Popen(["sh", str(claude.plugin / "scripts" / "run.sh"), "stop"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env=env, cwd=claude.cwd)
    p.stdin.write(json.dumps({"session_id": claude.session, "cwd": str(claude.cwd), "prompt_id": "m1"}))
    p.stdin.close()
    for line in p.stderr:
        if "Running all tests" in line:
            p.terminate()
            break
    assert p.stdout.read() == "" and p.wait(20) == 0
    assert notes.read_text() == before


# ---- where a session starts -----------------------------------------------------------------------------------------
def test_the_start_is_saved_once(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD})
    commit(claude.project)
    claude.hook("SessionStart", source="resume")
    claude.hook("SessionStart", source="compact")
    assert blocked(claude.stop())


def test_a_session_from_before_the_first_commit(plugin, python, tmp_path) -> None:
    project = tmp_path / "new"
    project.mkdir()
    git(project, "init", "--quiet", "--initial-branch=main")
    claude = Claude(plugin, project, tmp_path / "data", python).start()
    write(project, {**CALC, ".gitignore": "__pycache__/\n"})
    assert "has no commits yet" in said(claude.stop())
    commit(project)
    write(project, {"calc.py": BAD})
    commit(project)
    assert blocked(claude.stop())


def test_a_worktree_claude_moves_to_is_checked_there(claude) -> None:
    claude.start()
    git(claude.project, "worktree", "add", "--quiet", str(claude.project / ".claude" / "worktrees" / "w"))
    claude.cwd = claude.project / ".claude" / "worktrees" / "w"
    write(claude.cwd, {"calc.py": BAD})
    assert blocked(claude.stop())


def test_a_subfolder_claude_moves_to_does_not_shrink_the_check(claude) -> None:
    write(claude.project, {"part/pyproject.toml": "", "part/tests/test_part.py": "def test_part():\n    pass\n"})
    commit(claude.project)
    claude.start()
    write(claude.project, {"calc.py": BAD})
    claude.cwd = claude.project / "part"
    assert blocked(claude.stop())


def test_projects_it_cannot_help_get_one_line_at_most(plugin, python, tmp_path) -> None:
    pages = Claude(plugin, new_project(tmp_path / "pages", {"index.js": "1\n"}), tmp_path / "data", python, "a").start()
    write(pages.project, {"index.js": "2\n"})
    assert "no Python files" in said(pages.stop())
    write(pages.project, {"index.js": "3\n"})
    assert pages.stop() == {}
    (tmp_path / "loose").mkdir()
    loose = Claude(plugin, tmp_path / "loose", tmp_path / "data", python, "b").start()
    assert loose.stop() == {}
    (loose.project / "app.py").write_text("print(1)\n")
    assert "not a git project" in said(loose.stop())
    assert loose.stop() == {}


# ---- which Python ---------------------------------------------------------------------------------------------------
def test_the_persons_only_python_may_be_the_one_that_runs_the_plugin(claude, tmp_path, python) -> None:
    """No virtualenv anywhere: the check must neither refuse this Python nor take its folder off the tests' PATH."""
    write(claude.project, {"tests/test_path.py": "import shutil\n\n\ndef test_path():\n    assert shutil.which('only-here')\n"})
    commit(claude.project)
    (python.parent / "only-here").write_text("#!/bin/sh\n")
    (python.parent / "only-here").chmod(0o755)
    del claude.env["VIRTUAL_ENV"]
    claude.env["PATH"] = f"{python.parent}{os.pathsep}{claude.env['PATH']}"
    claude.start()
    write(claude.project, {"calc.py": GOOD + "\n"})
    assert "CHECKED" in said(claude.stop())


def test_a_computer_without_a_new_enough_python(claude, tmp_path) -> None:
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("sh", "dirname", "mkdir", "git"):
        (tools / tool).symlink_to(shutil.which(tool))
    claude.env |= {"PATH": str(tools), "HOME": str(tmp_path)}
    if Path("/usr/local/bin/python3").exists() or Path("/opt/homebrew/bin/python3").exists():
        pytest.skip("this computer has a Python in a place the launcher looks at by its full path")
    assert claude.hook("SessionStart", source="startup") == {}
    assert "needs Python 3" in said(claude.stop())
    assert claude.stop() == {}
    assert "needs Python 3" in claude.check()


# ---- the command ----------------------------------------------------------------------------------------------------
def test_the_command_compares_with_the_start_and_is_not_repeated_by_the_hook(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD})
    commit(claude.project)
    report = claude.check()
    assert "(where this session started)" in report and "Verdict: NOT READY. Fix test_add." in report
    assert claude.stop() == {}
    write(claude.project, {"calc.py": BAD + "\n"})
    assert blocked(claude.stop())


def test_the_command_takes_the_checks_own_options(claude) -> None:
    claude.start()
    write(claude.project, {"calc.py": BAD, "tests/test_fine.py": "def test_fine():\n    pass\n"})
    commit(claude.project)
    write(claude.project, {"calc.py": BAD + "\n"})
    report = claude.check("--base", "HEAD")
    assert "ALREADY BROKEN (1)" in report and "(the commit you named)" in report
    assert blocked(claude.stop())                                # another question was answered, not this one


def test_the_command_works_without_a_known_session(claude) -> None:
    write(claude.project, {"calc.py": BAD})
    report = claude.check()
    assert "Verdict: NOT READY" in report and "\n  To include" not in report.replace("/blastradius:check", "")


# ---- the package ----------------------------------------------------------------------------------------------------
def test_the_example_project(plugin, python, tmp_path) -> None:
    project = example(tmp_path / "shop")
    git(project, "stash", "--quiet", "--include-untracked")
    claude = Claude(plugin, project, tmp_path / "data", python).start()
    git(project, "stash", "pop", "--quiet")
    reason = claude.stop()["reason"]
    assert all(f"::{name}" in reason for name in ("test_checkout_total", "test_new_coupon", "test_price[gbp]", "test_gift_wrap", "test_refund"))
    assert "test_old_login" not in reason


def test_the_project_is_not_touched(claude) -> None:
    def everything() -> dict:
        return {str(p.relative_to(claude.project)): (p.lstat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                for p in claude.project.rglob("*") if p.is_file()}

    write(claude.project, {"calc.py": BAD})
    before = everything()
    claude.start()
    write(claude.project, {"new.py": "x = 1\n"})
    assert blocked(claude.stop())
    claude.check()
    (claude.project / "new.py").unlink()
    assert everything() == before


def installed(version: str) -> str:
    """This computer's Python of that version, or skip."""
    found = next((p for p in (shutil.which(f"python{version}"), shutil.which("python3")) if p and
                  subprocess.run([p, "-c", f"import sys; sys.exit(sys.version_info[:2] != {tuple(map(int, version.split('.')))})"]).returncode == 0), None)
    return found or pytest.skip(f"no Python {version} here")


@pytest.mark.parametrize("version", ["3.9", "3.10", "3.11", "3.14"])
def test_it_needs_no_installed_package(claude, version) -> None:
    """Nothing but Python itself: no site-packages, so a package the check came to need would be missed here."""
    found = installed(version)
    claude.start()
    write(claude.project, {"calc.py": BAD})
    event = json.dumps({"session_id": claude.session, "cwd": str(claude.cwd), "prompt_id": "m1"})
    p = claude.run([found, "-I", "-S", str(claude.plugin / "scripts" / "plugin.py"), "stop"], event)
    assert blocked(json.loads(p.stdout)), p.stderr


@pytest.mark.parametrize("version", ["3.9", "3.10", "3.14"])
def test_every_python_gives_the_same_answer(plugin, python, tmp_path, version) -> None:
    """The whole answer for the example project, against the one from Python 3.11."""
    project = example(tmp_path / "shop")
    claude = Claude(plugin, project, tmp_path / "data", python)

    def answer(of: str) -> dict:
        claude.env["TMPDIR"] = str(tmp_path / of)               # the example's unreliable test counts its runs there
        (tmp_path / of).mkdir()
        p = claude.run([installed(of), "-I", "-S", str(plugin / "scripts" / "plugin.py"), "check", str(claude.data), "--json"])
        return json.loads(re.sub(r'("[a-z_]*seconds": )[\d.]+', r"\g<1>0", p.stdout[p.stdout.index("{"):]))

    old, new = answer(version), answer("3.11")
    assert new["verdict"] == "NOT_READY"
    assert old == new


def test_the_module_list_for_python_3_9(plugin) -> None:
    """Python has its own list from 3.10 on, so the one read from the folder is compared there."""
    code = "import sys; sys.path.insert(0, sys.argv[1]); import older_python as o; a, b = o.stdlib_names(), sys.stdlib_module_names; " \
           "print(sorted(b - a), sorted(n for n in a - b if n[0] != '_'))"
    p = subprocess.run([installed("3.10"), "-I", "-c", code, str(plugin / "scripts")], capture_output=True, text=True)
    assert p.stdout.strip() == "[] ['xxsubtype']", p.stderr


@pytest.mark.parametrize("there, used", [(["3.9", "3.14"], "3.14"), (["3.9", "3.10"], "3.9 or 3.10"), (["3.8"], None)])
def test_it_takes_the_newest_kind_of_python_there_is(claude, tmp_path, there, used) -> None:
    """Stand-ins that say their version and stop: only the choice run.sh makes is tested here."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("sh", "dirname", "mkdir", "cat", "touch"):
        (tools / name).symlink_to(shutil.which(name))
    for version in there:
        (tools / f"python{version}").write_text(
            f"#!/bin/sh\n[ \"$2\" = -c ] || {{ echo used {version}; exit; }}\n"
            f"case \"$3\" in *'(3, 11)'*) [ {version[2:]} -ge 11 ];; *'(3, 9)'*) [ {version[2:]} -ge 9 ];; *) exit 1;; esac\n")
        (tools / f"python{version}").chmod(0o755)
    claude.env.update(PATH=str(tools), HOME=str(tmp_path))
    out = claude.check().strip()
    if used is None:
        assert "It needs Python 3.9 or newer, and there is none" in out
    else:
        assert out.removeprefix("used ") in used


def test_a_folder_that_is_not_a_build_is_left_alone(tmp_path) -> None:
    (tmp_path / "thesis.txt").write_text("years of work")
    with pytest.raises(SystemExit):
        build(tmp_path)
    assert (tmp_path / "thesis.txt").exists()


def test_a_new_build_keeps_the_repository_it_is_in(tmp_path) -> None:
    build(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / "old.py").write_text("")
    build(tmp_path)
    assert (tmp_path / ".git").is_dir() and not (tmp_path / "old.py").exists()
    assert re.fullmatch(r"\d+\.\d+\.\d+", json.loads((tmp_path / ".claude-plugin" / "plugin.json").read_text())["version"])
