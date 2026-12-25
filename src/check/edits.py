"""Did a change to the tests hide a break? The files needed to run the old tests on the new code.

Every changed file that belongs to the tests gets its old version back in a copy of the new code. A test that passes in
its new version and fails there passes only because it was edited. Why it fails is for a person to judge.
"""

from __future__ import annotations

import ast
import doctest
import re
import shutil
from collections import defaultdict
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

from src.check import project as pj

BACK, CODE, BOTH = "back", "code", "both"     # what to do with a changed file: put the old version back, leave it, can't tell


def _in_tests_folder(copies: pj.Copies, path: str, with_tests: set[str]) -> bool:
    """In ``tests/``, in ``unit_tests/``, ``unittests/`` and the like, or in ``test/`` or ``testing/`` outside a package.

    Putting back the old version of a file of code would hide a break in it. So ``mylib/testing/``, usually part of the
    library, counts as code, and so does a folder such as ``ab_tests/`` when pytest found no tests in it, or only in its
    own ``tests/``.
    """
    for folder in PurePosixPath(path).parents:
        name = folder.name.lower()
        if name in ("tests", "__snapshots__"):
            return True
        if name in ("test", "testing"):
            # As it was before, so that a new __init__.py can't turn tests into code.
            side = copies.old if (copies.old / folder.parent).is_dir() else copies.new
            if not (side / folder.parent / "__init__.py").exists():
                return True
        elif pj.TESTS_FOLDER.fullmatch(name) and folder in map(_nearest_tests_folder, with_tests):
            return True
    return False


def _nearest_tests_folder(path: str) -> PurePosixPath | None:
    return next((folder for folder in PurePosixPath(path).parents if pj.TESTS_FOLDER.fullmatch(folder.name.lower())), None)


def behind_links(cmp: pj.Comparison, copies: pj.Copies, with_tests: set[str]) -> set[str]:
    """Changed files that pytest knows by another path: test files, or folders named like tests, that are links."""
    targets = set()
    for side in (copies.old, copies.new):
        for path in {p for f in with_tests for p in (PurePosixPath(f), *PurePosixPath(f).parents[:-1])}:
            real = (side / path).resolve()
            if (side / path).is_symlink() and side.resolve() in real.parents and (str(path) in with_tests or pj.TESTS_FOLDER.fullmatch(path.name.lower())):
                targets.add(real.relative_to(side.resolve()))
    return {p for p in cmp.changed if targets & {PurePosixPath(p), *PurePosixPath(p).parents}}


def ignored_files(cmp: pj.Comparison, copies: pj.Copies, with_tests: set[str]) -> list[str]:
    """Files of tests that git ignores, when this change edits a .gitignore. Git can't say what else changed in them."""
    if not any(PurePosixPath(p).name == ".gitignore" for p in cmp.changed):
        return []
    folders = {folder for f in with_tests for folder in PurePosixPath(f).parents}
    return sorted(p for p in copies.ignored if p in with_tests or PurePosixPath(p).name == "conftest.py" and PurePosixPath(p).parent in folders
                  or p.endswith(".py") and _in_tests_folder(copies, p, with_tests))


def _tests_in_code(text: str, names: set[str]) -> dict[str, list]:
    """The tests written inside a file of code: examples in docstrings and ``__test__``, and the ``names`` pytest collected."""
    found = defaultdict(list)

    def look(node: ast.AST, name: str) -> None:
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            while f"{name} examples" in found:
                name += "'"                           # a second function of this name, such as a property's setter
            found[f"{name} examples"] = [(e.source, e.want, e.options) for e in doctest.DocTestParser().get_examples(ast.get_docstring(node) or "")]
        for child in ast.iter_child_nodes(node):
            look(child, f"{name}.{child.name}" if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) else name)

    try:
        module = ast.parse(text)
        look(module, "")
    except (SyntaxError, ValueError):
        return {"": [text]}
    for node in module.body:
        if getattr(node, "name", None) in names:
            found["tests"].append(ast.dump(node))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and "'__test__'" in ast.dump(node):
            entries = zip(node.value.keys, node.value.values, strict=True) if isinstance(node.value, ast.Dict) else [node]
            found["tests"] += [ast.dump(ast.Tuple(list(e))) if isinstance(e, tuple) else ast.dump(e) for e in entries]
    return found


def _same_tests_in_code(old: str, new: str, names: set[str]) -> bool:
    """Whether every old test is still there. More examples may follow the old ones; one put before them can change them."""
    was, now = _tests_in_code(old, names), _tests_in_code(new, names)
    return set(was.pop("tests", [])) <= set(now.pop("tests", [])) and all(now.get(name, [])[:len(tests)] == tests for name, tests in was.items())


def _named_like_tests(path: str, patterns: list[str]) -> bool:
    """By pytest's usual names or the project's own. A pattern such as ``*.py`` says nothing about a file."""
    named = [p for p in patterns if not fnmatch("any_name.py", p)]
    return pj.is_test_file(path) or any(fnmatch(PurePosixPath(path).name, n) or fnmatch(path, n) for n in named)


def sort_files(cmp: pj.Comparison, copies: pj.Copies, with_tests: set[str], linked: set[str], ids: set[str], patterns: list[str]) -> dict[str, str]:
    """BACK, CODE or BOTH for each changed file that may belong to the tests.

    Args:
        cmp: The comparison.
        copies: The clean copies of the old and the new code.
        with_tests: Files pytest found tests in, on either side.
        linked: More of them, see ``behind_links``.
        ids: The tests pytest found, on either side.
        patterns: The project's ``python_files``: how it names its test files.
    """
    listed = set(pj.edited_tests(cmp, with_tests))
    found = {}
    for path in cmp.changed:
        p = PurePosixPath(path)
        if path in listed and p.name in pj.PYTEST_SETTINGS or p.name == "conftest.py" or p.suffix in (".ambr", ".snap") \
                or _in_tests_folder(copies, path, with_tests) or path in linked or path in cmp.moved or path in cmp.moved.values():
            found[path] = BACK
        elif path in with_tests:
            if p.suffix != ".py" or _named_like_tests(path, patterns):
                found[path] = BACK
            elif not _same_tests_in_code(pj.old_text(cmp, path) or "", pj.new_text(cmp, path) or "",
                                         {re.split(r"::|\[", i)[1] for i in ids if i.startswith(path + "::")}):
                found[path] = BOTH
        elif path in listed:
            found[path] = CODE
    return found


def worth_a_run(cmp: pj.Comparison, files: dict[str, str], with_tests: set[str], with_tests_now: set[str]) -> bool:
    """Whether the old tests could act differently from the new ones: not when test files were only deleted.

    A new test file counts, because what it does while it loads can change the code for every other test. A deleted file
    can still have tests now, when its folder was replaced by a link.
    """
    return any(cmp.changed[path] != "D" or path not in cmp.moved.values() and (path not in with_tests or path in with_tests_now)
               for path, kind in files.items() if kind == BACK)


def copy_with_old_tests(copies: pj.Copies, files: dict[str, str], dest: Path) -> None:
    """The new code with the old version of every file that belongs to the tests."""
    shutil.copytree(copies.new, dest, symlinks=True)
    back = sorted(p for p, kind in files.items() if kind == BACK)
    for path in back:
        file = dest / path
        if not pj.through_link(dest, path) and (file.is_symlink() or file.is_file()):    # behind a link may lie the user's own file
            file.unlink()
    for path in back:
        if (copies.old / path).is_symlink() or (copies.old / path).is_file():
            pj.put(copies.old / path, dest, path)


def moved_tests(cmp: pj.Comparison, copies: pj.Copies) -> dict[str, str]:
    """New path -> old path of files that only moved: one deleted and one added file with the same bytes.

    Before the first run nobody knows which of them have tests; ``keep_moved_tests`` drops the others.
    """
    same: dict[bytes, dict[str, list[str]]] = defaultdict(lambda: {"A": [], "D": []})
    for path, status in cmp.changed.items():
        file = (copies.new if status == "A" else copies.old) / path
        if status in ("A", "D") and PurePosixPath(path).name not in ("conftest.py", "__init__.py") and path.endswith(".py") and file.is_file() and not file.is_symlink():
            same[file.read_bytes()][status].append(path)
    return {s["A"][0]: s["D"][0] for s in same.values() if len(s["A"]) == len(s["D"]) == 1}


def keep_moved_tests(cmp: pj.Comparison, with_tests: set[str], patterns: list[str]) -> None:
    """Forget moved files that are code, so that they are neither put back nor reported as tests."""
    for new, old in list(cmp.moved.items()):
        if not (pj.is_test_file(new) and pj.is_test_file(old) or new in with_tests and _named_like_tests(new, patterns)):
            del cmp.moved[new]
