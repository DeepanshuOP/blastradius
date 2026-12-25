"""Did a change to the tests hide a break? The files needed to run the old tests on the new code.

Every changed file that belongs to the tests gets its old version back in a copy of the new code. A test that passes in
its new version and fails there passes only because it was edited. Why it fails is for a person to judge.
"""

from __future__ import annotations

import ast
import re
import shutil
from collections import defaultdict
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

from src.check import project as pj

BACK, CODE, BOTH = "back", "code", "both"     # what to do with a changed file: put the old version back, leave it, can't tell


def _in_tests_folder(copies: pj.Copies, path: str) -> bool:
    """In ``tests/`` (or ``unit_tests/`` and the like), or in ``test/`` or ``testing/`` outside a package.

    ``mylib/testing/`` is usually part of the library. Its old version would hide a break in it, so it counts as code.
    """
    for folder in PurePosixPath(path).parents:
        name = folder.name.lower()
        if re.fullmatch(r"(.*[_-])?tests([_-].*)?|__snapshots__", name):
            return True
        if name in ("test", "testing") and not any((side / folder.parent / "__init__.py").exists() for side in (copies.old, copies.new)):
            return True
    return False


def _tests_in_code(text: str) -> list[str]:
    """The tests written inside a file of code: docstrings with examples, and test functions and classes."""
    try:
        nodes = list(ast.walk(ast.parse(text)))
    except (SyntaxError, ValueError):
        return [text]
    docs = [ast.get_docstring(n) or "" for n in nodes if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
    return [t for t in docs if ">>>" in t] + [ast.dump(n) for n in nodes if getattr(n, "name", None) and str(n.name).lower().startswith("test")]


def sort_files(cmp: pj.Comparison, copies: pj.Copies, with_tests: set[str], patterns: list[str]) -> dict[str, str]:
    """BACK, CODE or BOTH for each changed file that may belong to the tests.

    Args:
        cmp: The comparison.
        copies: The clean copies of the old and the new code.
        with_tests: Files pytest found tests in, on either side.
        patterns: The project's ``python_files``: how it names its test files.
    """
    listed = set(pj.edited_tests(cmp, with_tests))
    named = [p for p in patterns if not fnmatch("any_name.py", p)]          # ``*.py`` says nothing about a file
    found = {}
    for path in cmp.changed:
        p = PurePosixPath(path)
        if path in listed and p.name in pj.PYTEST_SETTINGS or p.name == "conftest.py" or p.suffix in (".ambr", ".snap") \
                or _in_tests_folder(copies, path) or path in cmp.moved or path in cmp.moved.values():
            found[path] = BACK
        elif path in with_tests:
            if p.suffix != ".py" or pj.is_test_file(path) or any(fnmatch(p.name, n) or fnmatch(path, n) for n in named):
                found[path] = BACK
            elif _tests_in_code(pj.old_text(cmp, path) or "") != _tests_in_code(pj.new_text(cmp, path) or ""):
                found[path] = BOTH
        elif path in listed:
            found[path] = CODE
    return found


def worth_a_run(cmp: pj.Comparison, files: dict[str, str], with_tests: set[str], with_tests_now: set[str]) -> bool:
    """Whether the old tests could act differently from the new ones: not when test files were only added or deleted.

    A deleted file can still have tests now, when its folder was replaced by a link.
    """
    for path in (p for p, kind in files.items() if kind == BACK):
        status, name = cmp.changed[path], PurePosixPath(path).name
        if status == "M" or path in cmp.moved:
            return True
        if status == "D" and (path not in with_tests or path in with_tests_now) and path not in cmp.moved.values():
            return True
        # An added file can change the old tests too: a conftest.py, settings, or a module that hides one of the project's.
        if status == "A" and path not in with_tests and (name.endswith(".py") or name in pj.PYTEST_SETTINGS):
            return True
    return False


def copy_with_old_tests(copies: pj.Copies, files: dict[str, str], dest: Path) -> None:
    """The new code with the old version of every file that belongs to the tests."""
    shutil.copytree(copies.new, dest, symlinks=True)
    back = sorted(p for p, kind in files.items() if kind == BACK)
    for path in back:
        file = dest / path
        if not pj.through_link(dest, path) and (file.is_symlink() or file.is_file()):    # behind a link may lie the user's own file
            file.unlink()
    for path in back:
        if (copies.old / path).is_symlink() or (copies.old / path).exists():
            pj.put(copies.old / path, dest, path)


def moved_tests(cmp: pj.Comparison, copies: pj.Copies) -> dict[str, str]:
    """New path -> old path of test files that only moved: one deleted and one added file with the same bytes."""
    same: dict[bytes, dict[str, list[str]]] = defaultdict(lambda: {"A": [], "D": []})
    for path, status in cmp.changed.items():
        file = (copies.new if status == "A" else copies.old) / path
        if status in ("A", "D") and pj.is_test_file(path) and PurePosixPath(path).name != "conftest.py" and file.is_file() and not file.is_symlink():
            same[file.read_bytes()][status].append(path)
    return {s["A"][0]: s["D"][0] for s in same.values() if len(s["A"]) == len(s["D"]) == 1}
